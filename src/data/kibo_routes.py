"""Portable shiny routes. Each numbered segment is an independently replaceable recording."""

import base64
import json
import math
import os
from collections import deque
from dataclasses import dataclass, replace
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile

from src.core.user_data import KIBO_ROUTE_DIR
from src.data.game_map import map_catalog

SITE_RADIUS = 14.0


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


def _endpoints(file):
    with file.open("rb") as stream:
        header = json.loads(stream.readline())
        if "site" not in header:
            return _xz(header["start"]), _xz(header["end"])
        # V1 indexed the map pin. Decode only the first and last player fixes.
        first = json.loads(stream.readline())
        tail = deque(stream, maxlen=1)
        if not tail:
            raise ValueError(f"Missing route observations in {file.name}")
        return _xz(first[0]), _xz(json.loads(tail[0])[0])


@dataclass(frozen=True)
class KiboRoute:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    origin: tuple[float, float]
    sites: tuple[tuple[float, float], ...] = ()

    def start(self, index):
        return self.sites[index - 1] if index else self.origin

    def can_start(self, index, position):
        if math.dist(position, self.start(index)) > SITE_RADIUS:
            return False
        if index == 0:
            # Each lap teleports here, even after the first leg has been re-recorded.
            spawn = map_catalog()[self.area_id].waypoint(self.waypoint_id).spawn_xz
            return math.dist(position, spawn) <= SITE_RADIUS
        return True

    def segment(self, index) -> tuple[RoutePose, ...]:
        if not 0 <= index < len(self.sites):
            raise IndexError(index)
        with (self.directory / f"{index + 1:04}.jsonl").open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
            legacy = "site" in header
            path = tuple(RoutePose.load(json.loads(line), legacy=legacy) for line in stream)
        if (len(path) < 2 or path[-1].xz != self.sites[index] or not self.can_start(index, path[0].xz)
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


class KiboRouteStore:
    _lock = RLock()

    def __init__(self, directory=KIBO_ROUTE_DIR):
        self.directory = Path(directory)

    def create(self, name, area, waypoint, origin):
        if not name.strip() or waypoint.spawn_xz is None or waypoint.target_scene_id != area.scene_id:
            raise ValueError("Invalid route origin")
        origin = _xz(origin)
        if math.dist(origin, waypoint.spawn_xz) > SITE_RADIUS:
            raise ValueError("Route origin is too far from the waypoint")
        key = str(uuid4())
        self.directory.mkdir(parents=True, exist_ok=True)
        # Windows creates TemporaryDirectory with an owner-only ACL. A normal directory
        # inherits user_data permissions, so Explorer can copy a route recorded under UAC.
        folder = self.directory / key
        with self._lock:
            folder.mkdir()
            try:
                _write_lines(folder / "route.json", [{"version": 2, "name": name.strip(), "area": area.id,
                                                      "waypoint": waypoint.id, "origin": origin}])
            except BaseException:
                folder.rmdir()
                raise
        return self.load(key)

    def _folder(self, key):
        if not key or Path(key).name != key or key in (".", ".."):
            raise ValueError("Invalid route directory")
        return self.directory / key

    def load(self, key):
        # Accept renamed directories when a user copies a route between installations.
        folder = self._folder(key)
        with self._lock:
            data = json.loads((folder / "route.json").read_text(encoding="utf-8"))
            if data["version"] not in (1, 2):
                raise ValueError("Unsupported route version")
            area = map_catalog()[data["area"]]
            waypoint = area.waypoint(data["waypoint"])
            origin = _xz(data["origin"]) if data["version"] == 2 else waypoint.spawn_xz
            sites = []
            files = sorted(folder.glob("*.jsonl"), key=lambda p: int(p.stem))
            for i, file in enumerate(files, 1):
                if file.name != f"{i:04}.jsonl":
                    raise ValueError(f"Missing route segment {i}")
                start, end = _endpoints(file)
                if i == 1:
                    origin = start
                # Check continuity when opening a segment for playback. Old routes
                # with a gap between player fixes must remain editable.
                sites.append(end)
            if waypoint.spawn_xz is None or math.dist(origin, waypoint.spawn_xz) > SITE_RADIUS:
                raise ValueError("Invalid route origin")
            return KiboRoute(folder, data["name"], area.id, waypoint.id, origin, tuple(sites))

    def folders(self):
        return sorted(file.parent.name for file in self.directory.glob("*/route.json"))

    def delete(self, key):
        with self._lock:
            root = self.directory.resolve(strict=True)
            folder = self._folder(key).resolve(strict=True)
            if folder.parent != root or folder != root / key or not (folder / "route.json").is_file():
                raise ValueError("Invalid route directory")
            # Move the whole folder in one operation, including recordings copied from another installation.
            directory = QFile(str(folder))
            if not directory.moveToTrash():
                raise OSError(directory.errorString())

    def save_segment(self, route, index, path):
        with self._lock:
            current = self.load(route.directory.name)
            if current != route or not 0 <= index <= len(current.sites):
                raise ValueError("Route changed during recording")
            if len(path) < 2:
                raise ValueError("Missing route observations")
            start, end = _xz(path[0].xz), _xz(path[-1].xz)
            if not current.can_start(index, start):
                raise ValueError("Recording does not connect to the route origin")
            if index + 1 < len(current.sites):
                following, _ = _endpoints(current.directory / f"{index + 2:04}.jsonl")
                if math.dist(end, following) > SITE_RADIUS:
                    raise DisconnectedSegment("Recording does not connect to the next segment")
            _write_lines(current.directory / f"{index + 1:04}.jsonl",
                         chain([{"start": start, "end": end}], (p.dump() for p in path)))
            sites = (*current.sites[:index], end, *current.sites[index + 1:])
            return replace(current, origin=start if index == 0 else current.origin, sites=sites)


route_store = KiboRouteStore()
