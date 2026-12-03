"""Portable routes. Each numbered segment owns its destination and action options."""

import base64
import json
import math
import os
from collections import deque
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile

from src.core.user_data import LEGACY_ROUTE_DIR, ROUTE_DIR, ROUTE_META_NAME
from src.data.game_map import map_catalog

POINT_RADIUS = 14.0
LEGACY_TYPE = "shiny"
DEFAULT_META = Path(__file__).with_name("default_meta.py")


def _options(value):
    if not isinstance(value, dict):
        raise ValueError("Route options must be a JSON object")
    return value


def _type_id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing route type")
    return value


class DisconnectedSegment(ValueError):
    """A replacement would leave the following segment out of reach."""


def _xz(values):
    x, z = map(float, values)
    if not (math.isfinite(x) and math.isfinite(z)):
        raise ValueError("Invalid world coordinates")
    return x, z


@dataclass(frozen=True)
class RoutePose:
    xz: tuple[float, float]
    flying: bool
    jump: bool = False
    scene: bytes = b""
    lift: int = 0

    def dump(self):
        return [self.xz, self.flying, self.jump, base64.b64encode(self.scene).decode("ascii"), self.lift]

    @classmethod
    def load(cls, row, *, legacy=False):
        if legacy:
            # Old recordings stored the distance and screen position of a map marker.
            xz, flying, jump, _, scene, _, *hint = row
            (lift,) = hint or [0]
        else:
            xz, flying, jump, scene, lift = row
        if lift not in (-1, 0, 1):
            raise ValueError("Invalid vertical direction")
        if type(flying) is not bool or type(jump) is not bool:
            raise ValueError("Invalid movement mode")
        scene = base64.b64decode(scene, validate=True)
        if flying and not scene:
            raise ValueError("Missing flight observation")
        return cls(_xz(xz), flying, jump, scene, lift)


@dataclass(frozen=True)
class RoutePoint:
    xz: tuple[float, float]
    options: dict = field(default_factory=dict)


def _endpoints(file):
    with file.open("rb") as stream:
        header = json.loads(stream.readline())
        if "site" not in header:
            return _xz(header["start"]), RoutePoint(_xz(header["end"]), _options(header.get("options", {})))
        # V1 indexed the map pin. Decode only the first and last player fixes.
        first = json.loads(stream.readline())
        tail = deque(stream, maxlen=1)
        if not tail:
            raise ValueError(f"Missing route observations in {file.name}")
        return _xz(first[0]), RoutePoint(_xz(json.loads(tail[0])[0]))


@dataclass(frozen=True)
class Route:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    origin: tuple[float, float]
    type_id: str
    points: tuple[RoutePoint, ...] = ()
    options: dict = field(default_factory=dict)

    @property
    def meta_file(self) -> Path:
        return self.directory / ROUTE_META_NAME

    def start(self, index):
        return self.points[index - 1].xz if index else self.origin

    def can_start(self, index, position):
        if math.dist(position, self.start(index)) > POINT_RADIUS:
            return False
        if index == 0:
            # Each lap teleports here, even after the first leg has been re-recorded.
            spawn = map_catalog()[self.area_id].waypoint(self.waypoint_id).spawn_xz
            return math.dist(position, spawn) <= POINT_RADIUS
        return True

    def segment(self, index) -> tuple[RoutePose, ...]:
        if not 0 <= index < len(self.points):
            raise IndexError(index)
        with (self.directory / f"{index + 1:04}.jsonl").open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
            legacy = "site" in header
            path = tuple(RoutePose.load(json.loads(line), legacy=legacy) for line in stream)
        if (len(path) < 2 or path[-1].xz != self.points[index].xz or not self.can_start(index, path[0].xz)
                or (not legacy and path[0].xz != _xz(header["start"]))):
            raise ValueError(f"Invalid route segment {index + 1}")
        return path


def _write_lines(file, records):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            tmp = Path(stream.name)
            for record in records:
                json.dump(record, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                stream.write("\n")
        os.replace(tmp, file)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _copy_missing(source, target):
    if target.exists():
        return
    contents = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("xb") as stream:
            stream.write(contents)
    except FileExistsError:
        pass


class RouteStore:
    _lock = RLock()

    def __init__(self, directory=ROUTE_DIR):
        self.directory = Path(directory)

    def _migrate_legacy(self):
        self._move_legacy_routes()
        shared = self.directory / ROUTE_META_NAME
        if not shared.is_file():
            return
        # Migrate the previous library-wide file once, before creating any new route.
        # Preserve sibling imports and never replace a route's existing customization.
        helpers = [p for p in self.directory.glob("*.py") if p != shared]
        for manifest in self.directory.glob("*/route.json"):
            folder = manifest.parent
            target = folder / ROUTE_META_NAME
            if target.exists() or folder.is_symlink() or folder.is_junction():
                continue
            for helper in helpers:
                _copy_missing(helper, folder / helper.name)
            _copy_missing(shared, target)
        backup = shared.with_suffix(".py.bak")
        if backup.exists():
            backup = shared.with_name(f"meta-{uuid4()}.py.bak")
        shared.rename(backup)

    def _move_legacy_routes(self):
        # Keep folder keys used by existing task configs. Never merge two recordings.
        if self.directory.absolute() != ROUTE_DIR.absolute() or not LEGACY_ROUTE_DIR.is_dir():
            return
        root = LEGACY_ROUTE_DIR.resolve()
        for manifest in LEGACY_ROUTE_DIR.glob("*/route.json"):
            folder = manifest.parent
            if folder.resolve().parent != root or folder.is_symlink() or folder.is_junction():
                continue
            self.directory.mkdir(parents=True, exist_ok=True)
            target = self.directory / folder.name
            if target.exists():
                target = self.directory / f"{folder.name}-legacy-{uuid4()}"
            try:
                folder.rename(target)
            except FileNotFoundError:
                if folder.exists():
                    raise
        try:
            LEGACY_ROUTE_DIR.rmdir()  # Only remove the old container if it is empty.
        except OSError:
            pass

    def create(self, name, area, waypoint, origin, *, type_id, options=None):
        type_id = _type_id(type_id)
        options = _options({} if options is None else options)
        if not name.strip() or waypoint.spawn_xz is None or waypoint.target_scene_id != area.scene_id:
            raise ValueError("Invalid route origin")
        origin = _xz(origin)
        if math.dist(origin, waypoint.spawn_xz) > POINT_RADIUS:
            raise ValueError("Route origin is too far from the waypoint")
        key = str(uuid4())
        # Windows creates TemporaryDirectory with an owner-only ACL. A normal directory
        # inherits user_data permissions, so Explorer can copy a route recorded under UAC.
        folder = self.directory / key
        with self._lock:
            self._migrate_legacy()
            self.directory.mkdir(parents=True, exist_ok=True)
            folder.mkdir()
            try:
                _copy_missing(DEFAULT_META, folder / ROUTE_META_NAME)
                _write_lines(folder / "route.json", [{"version": 3, "type": type_id, "name": name.strip(),
                                                      "area": area.id, "waypoint": waypoint.id,
                                                      "origin": origin, "options": options}])
            except BaseException:
                (folder / ROUTE_META_NAME).unlink(missing_ok=True)
                folder.rmdir()
                raise
        return self.load(key)

    def _folder(self, key):
        if not key or Path(key).name != key or key in (".", ".."):
            raise ValueError("Invalid route directory")
        folder = self.directory / key
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("Invalid route directory")
        return folder

    def load(self, key):
        # Accept renamed directories when a user copies a route between installations.
        folder = self._folder(key)
        with self._lock:
            self._migrate_legacy()
            data = json.loads((folder / "route.json").read_text(encoding="utf-8"))
            if data["version"] not in (1, 2, 3):
                raise ValueError("Unsupported route version")
            type_id = LEGACY_TYPE if data["version"] < 3 else _type_id(data.get("type"))
            area = map_catalog()[data["area"]]
            waypoint = area.waypoint(data["waypoint"])
            origin = _xz(data["origin"]) if data["version"] >= 2 else waypoint.spawn_xz
            points = []
            files = sorted(folder.glob("*.jsonl"), key=lambda p: int(p.stem))
            for i, file in enumerate(files, 1):
                if file.name != f"{i:04}.jsonl":
                    raise ValueError(f"Missing route segment {i}")
                start, end = _endpoints(file)
                if i == 1:
                    origin = start
                # Check continuity when opening a segment for playback. Old routes
                # with a gap between player fixes must remain editable.
                points.append(end)
            if waypoint.spawn_xz is None or math.dist(origin, waypoint.spawn_xz) > POINT_RADIUS:
                raise ValueError("Invalid route origin")
            _copy_missing(DEFAULT_META, folder / ROUTE_META_NAME)
            return Route(folder, data["name"], area.id, waypoint.id, origin, type_id, tuple(points),
                         _options(data.get("options", {})))

    def folders(self):
        with self._lock:
            self._migrate_legacy()
            return sorted(file.parent.name for file in self.directory.glob("*/route.json"))

    def set_type(self, route: Route, type_id: str) -> Route:
        """Switch behavior without rewriting recordings or discarding custom options."""
        type_id = _type_id(type_id)
        with self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            if current.type_id == type_id:
                return current
            manifest = current.directory / "route.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data.update(version=3, type=type_id)
            data.setdefault("origin", current.origin)
            data.setdefault("options", current.options)
            _write_lines(manifest, [data])
            return replace(current, type_id=type_id)

    def delete(self, key):
        with self._lock:
            self._migrate_legacy()
            root = self.directory.resolve(strict=True)
            folder = self._folder(key).resolve(strict=True)
            if folder.parent != root or folder != root / key or not (folder / "route.json").is_file():
                raise ValueError("Invalid route directory")
            # Move the whole folder in one operation, including recordings copied from another installation.
            directory = QFile(str(folder))
            if not directory.moveToTrash():
                raise OSError(directory.errorString())

    def save_segment(self, route, index, path, *, options=None):
        with self._lock:
            current = self.load(route.directory.name)
            if current != route or not 0 <= index <= len(current.points):
                raise ValueError("Route changed during recording")
            if len(path) < 2:
                raise ValueError("Missing route observations")
            start, end = _xz(path[0].xz), _xz(path[-1].xz)
            if not current.can_start(index, start):
                raise ValueError("Recording does not connect to the route origin")
            if index + 1 < len(current.points):
                following, _ = _endpoints(current.directory / f"{index + 2:04}.jsonl")
                if math.dist(end, following) > POINT_RADIUS:
                    raise DisconnectedSegment("Recording does not connect to the next segment")
            if options is None:
                options = current.points[index].options if index < len(current.points) else {}
            point = RoutePoint(end, _options(options))
            _write_lines(current.directory / f"{index + 1:04}.jsonl",
                         chain([{"start": start, "end": end, "options": options}], (p.dump() for p in path)))
            points = (*current.points[:index], point, *current.points[index + 1:])
            return replace(current, origin=start if index == 0 else current.origin, points=points)


route_store = RouteStore()
