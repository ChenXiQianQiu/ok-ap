"""Desktop workshop transport. Only the primary API receives the user's login."""

import base64
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from urllib.parse import urljoin, urlsplit

import requests
import win32crypt
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.core.user_data import WORKSHOP_DIR
from src.workshop.package import MAX_ARCHIVE

DEFAULT_ORIGIN = "https://ok-ap-workshop.longersausage.com"
OFFICIAL_PUBLIC_KEY = "iOeumtr5T/46Q6AHwfSSNdrDB5a1e+9ZZ4bm7fgtslw="
_LOCK = RLock()


class WorkshopError(ValueError):
    """A protocol error safe to display in the workshop."""


class WorkshopUnavailable(WorkshopError):
    """A transient service failure that permits public reads from a mirror."""


_TRANSIENT = (requests.RequestException, WorkshopUnavailable)


def _origin(url: str, *, local: bool) -> str:
    parts = urlsplit(url)
    loopback = local and parts.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or (parts.scheme != "https" and not (parts.scheme == "http" and loopback))):
        raise WorkshopError("Expected HTTPS or a local development server")
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def verify_release(release: dict, key: bytes, work_id: int, version_id: int) -> None:
    if (release.get("work_id") != work_id or release.get("version_id") != version_id
            or release.get("type") not in ("route", "combat")
            or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", str(release.get("version")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(release.get("sha256")))
            or type(release.get("file_size")) is not int or not 0 < release["file_size"] <= MAX_ARCHIVE):
        raise WorkshopError("Unexpected workshop release metadata")
    fields = ("work_id", "version_id", "type", "version", "sha256", "file_size")
    message = "\n".join(["ok-ap-v1", *(str(release[field]) for field in fields)])
    try:
        signature = base64.b64decode(release["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(key).verify(signature, message.encode())
    except (InvalidSignature, ValueError, KeyError, TypeError) as exc:
        raise WorkshopError("Invalid workshop release signature") from exc


class WorkshopClient:
    def __init__(self, origin: str | None = None, directory: Path = WORKSHOP_DIR):
        self.origin = _origin(origin or os.getenv("OK_AP_WORKSHOP_URL") or DEFAULT_ORIGIN, local=True)
        self.local = urlsplit(self.origin).hostname in {"127.0.0.1", "localhost", "::1"}
        mirror = os.getenv("OK_AP_WORKSHOP_MIRROR")
        self.mirror = _origin(mirror, local=self.local) if mirror else None
        identity = hashlib.sha256(self.origin.encode()).hexdigest()
        self.account = directory / "accounts" / identity
        self.session = self.account / "login.dpapi"
        self.pin = self.account / "ed25519.pub"

    def _token(self) -> str | None:
        try:
            encrypted = self.session.read_bytes()
        except FileNotFoundError:
            return None
        return win32crypt.CryptUnprotectData(encrypted, self.origin.encode(), None, None, 1)[1].decode()

    def save_login(self, token: str):
        if not token or not token.isascii() or any(char.isspace() for char in token):
            raise WorkshopError("Invalid workshop login response")
        encrypted = win32crypt.CryptProtectData(token.encode(), "OK-AP", self.origin.encode(), None, None, 1)
        _write(self.session, encrypted)

    def logout(self):
        try:
            self.post("/auth/logout")
        finally:
            self.session.unlink(missing_ok=True)

    def _request(self, method, url, *, auth=False, params=None, body=None, binary=False, limit=2 * 1024 * 1024):
        headers = {}
        if auth and (token := self._token()):
            headers["Authorization"] = f"Bearer {token}"
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/zip"
        elif body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        for _ in range(4):
            origin = _origin(url, local=self.local)
            if origin != self.origin:
                headers.pop("Authorization", None)
            with requests.request(method, url, params=params, data=body, headers=headers, stream=True,
                                  timeout=(5, 45), allow_redirects=False) as response:
                if response.is_redirect and method == "GET" and binary:
                    url = urljoin(url, response.headers["Location"])
                    params = None
                    continue
                if not 200 <= response.status_code < 300:
                    detail = next(response.iter_content(4096), b"")
                    try:
                        message = json.loads(detail)["error"]
                    except (ValueError, TypeError, KeyError):
                        message = response.reason
                    if response.status_code == 401 and "Authorization" in headers:
                        self.session.unlink(missing_ok=True)
                    error = WorkshopUnavailable if response.status_code >= 500 else WorkshopError
                    raise error(f"HTTP {response.status_code} {message}")
                content = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    if len(content) + len(chunk) > limit:
                        raise WorkshopError("Workshop response exceeds the size limit")
                    content.extend(chunk)
                if binary:
                    return bytes(content)
                result = json.loads(content)
                if not isinstance(result, dict):
                    raise WorkshopError("Expected a JSON object from the workshop")
                return result
        raise WorkshopError("Too many workshop redirects")

    def get(self, path, **params):
        try:
            return self._request("GET", self.origin + "/api/v1" + path, auth=True, params=params)
        except _TRANSIENT:
            if not self.mirror or path == "/me" or params.get("scope", "all") != "all":
                raise
            return self._request("GET", self.mirror + "/api/v1" + path, params=params)

    def post(self, path, body=None):
        return self._request("POST", self.origin + "/api/v1" + path, auth=True, body=body or {})

    def delete_comment(self, comment_id: int):
        return self._request("DELETE", self.origin + f"/api/v1/comments/{comment_id}", auth=True)

    def device(self) -> dict:
        result = self._request("POST", self.origin + "/api/v1/auth/device", body={})
        if _origin(result["verification_url"], local=self.local) != self.origin:
            raise WorkshopError("Unexpected workshop sign-in address")
        return result

    def poll(self, device_code: str) -> dict:
        return self._request("POST", self.origin + "/api/v1/auth/device/poll", body={"device_code": device_code})

    def _public_key(self) -> bytes:
        configured = os.getenv("OK_AP_WORKSHOP_PUBLIC_KEY") or (
            OFFICIAL_PUBLIC_KEY if self.origin == DEFAULT_ORIGIN else ""
        )
        with _LOCK:
            if configured:
                return base64.b64decode(configured, validate=True)
            if self.pin.exists():
                return self.pin.read_bytes()
            config = self._request("GET", self.origin + "/api/v1/config")
            if config.get("api_version") != 1:
                raise WorkshopError("Unsupported workshop API version")
            key = base64.b64decode(config["public_key"], validate=True)
            Ed25519PublicKey.from_public_bytes(key)
            _write(self.pin, key)
            return key

    def cover(self, url: str) -> bytes:
        return self._file(url, limit=2 * 1024 * 1024)

    def source_archive(self, version_id: int) -> bytes:
        return self._file(f"/api/v1/versions/{version_id}/file", limit=MAX_ARCHIVE)

    def _file(self, path: str, *, limit: int) -> bytes:
        try:
            return self._request("GET", urljoin(self.origin, path), auth=True, binary=True, limit=limit)
        except _TRANSIENT:
            if not self.mirror or not path.startswith("/api/v1/versions/"):
                raise
            return self._request("GET", self.mirror + path, binary=True, limit=limit)

    def download(self, work_id: int, version_id: int) -> tuple[bytes, dict]:
        release = self.get(f"/works/{work_id}/download", version_id=version_id)
        verify_release(release, self._public_key(), work_id, version_id)
        path = f"/api/v1/versions/{version_id}/file"
        if release["url"] == self.origin + path:
            package = self._file(path, limit=release["file_size"])
        else:
            try:
                package = self._request("GET", release["url"], binary=True, limit=release["file_size"])
            except _TRANSIENT:
                package = self._file(path, limit=release["file_size"])
        if len(package) != release["file_size"] or hashlib.sha256(package).hexdigest() != release["sha256"]:
            raise WorkshopError("Downloaded file does not match the signed release")
        return package, {**release, "origin": self.origin}

    def updates(self, versions: list[dict]) -> list[dict]:
        result = []
        for start in range(0, len(versions), 100):
            batch = versions[start:start + 100]
            response = self._request("POST", self.origin + "/api/v1/updates", body={"items": batch})
            items = response["items"]
            keys = {(v["work_id"], v["version_id"]) for v in batch}
            if {(v["work_id"], v["version_id"]) for v in items} != keys:
                raise WorkshopError("Incomplete workshop update response")
            result.extend(items)
        return result
