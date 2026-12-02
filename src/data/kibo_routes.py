"""Portable shiny routes. Each numbered segment is an independently replaceable recording."""

import base64
import json
import math
import os
from dataclasses import dataclass, replace
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile

from src.core.user_data import KIBO_ROUTE_DIR
from src.data.game_map import map_catalog
from src.data.kibo_templates import KiboTemplate, KiboTemplateStore

SITE_RADIUS = 14.0
SAME_SITE = 5.0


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
    meters: int | None = None
    scene: bytes = b""  # Normalized grayscale scenery for airborne visual feedback.
    marker: tuple[float, float] | None = None  # normalized 960x540 scene marker
    lift: int = 0  # observed climb/descent intent, used only to choose a first probe

    def dump(self):
        return [self.xz, self.flying, self.jump, self.meters, base64.b64encode(self.scene).decode("ascii"),
                self.marker, self.lift]

    @classmethod
    def load(cls, row):
        xz, flying, jump, meters, scene, marker, *hint = row
        lift = hint[0] if hint else 0
        if len(hint) > 1 or lift not in (-1, 0, 1):
            raise ValueError("Invalid vertical direction")
        if type(flying) is not bool or type(jump) is not bool:
            raise ValueError("Invalid movement mode")
        if meters is not None and (type(meters) is not int or meters < 0):
            raise ValueError("Invalid tracker range")
        scene = base64.b64decode(scene, validate=True)
        if flying and not scene:
            raise ValueError("Missing flight observation")
        return cls(_xz(xz), flying, jump, meters, scene, _xz(marker) if marker is not None else None, lift)


@dataclass(frozen=True)
class RouteSegment:
    site: tuple[float, float]  # Tracked map pin, independent of where the player stopped.
    path: tuple[RoutePose, ...]


@dataclass(frozen=True)
class KiboRoute:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    kibo: KiboTemplate
    sites: tuple[tuple[float, float], ...] = ()

    def start(self, index):
        return self.sites[index - 1] if index else map_catalog()[self.area_id].waypoint(self.waypoint_id).spawn_xz

    def segment(self, index):
        if not 0 <= index < len(self.sites):
            raise IndexError(index)
        with (self.directory / f"{index + 1:04}.jsonl").open(encoding="utf-8") as stream:
            header = json.loads(next(stream))
            path = tuple(RoutePose.load(json.loads(line)) for line in stream)
        if (_xz(header["site"]) != self.sites[index] or len(path) < 2
                or math.dist(path[0].xz, self.start(index)) > SITE_RADIUS
                or math.dist(path[-1].xz, self.sites[index]) > SITE_RADIUS):
            raise ValueError(f"Invalid route segment {index + 1}")
        return RouteSegment(self.sites[index], path)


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

    def create(self, name, area, waypoint, item):
        if not name.strip() or waypoint.spawn_xz is None or waypoint.target_scene_id != area.scene_id:
            raise ValueError("Invalid route origin")
        key = str(uuid4())
        self.directory.mkdir(parents=True, exist_ok=True)
        # Windows creates TemporaryDirectory with an owner-only ACL. A normal directory
        # inherits user_data permissions, so Explorer can copy a route recorded under UAC.
        folder = self.directory / key
        with self._lock:
            folder.mkdir()
            try:
                KiboTemplateStore(folder).snapshot(item)
                # Publishing the manifest last makes a partially created route invisible.
                _write_lines(folder / "route.json", [{"version": 1, "name": name.strip(), "area": area.id,
                                                      "waypoint": waypoint.id, "kibo": item.uuid}])
            except BaseException:
                (folder / item.filename).unlink(missing_ok=True)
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
            if data["version"] != 1:
                raise ValueError("Unsupported route version")
            area = map_catalog()[data["area"]]
            waypoint = area.waypoint(data["waypoint"])
            item = KiboTemplateStore(folder).get(data["kibo"])
            # Segment coordinates are also in the small header of each file. A segment
            # replacement or append has a single atomic commit, with no dangling index.
            sites = []
            files = sorted(folder.glob("*.jsonl"), key=lambda p: int(p.stem))
            for i, file in enumerate(files, 1):
                if file.name != f"{i:04}.jsonl":
                    raise ValueError(f"Missing route segment {i}")
                with file.open(encoding="utf-8") as stream:
                    sites.append(_xz(json.loads(stream.readline())["site"]))
            return KiboRoute(folder, data["name"], area.id, waypoint.id, item, tuple(sites))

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

    def save_segment(self, route, index, segment):
        with self._lock:
            current = self.load(route.directory.name)
            if current.sites != route.sites or not 0 <= index <= len(current.sites):
                raise ValueError("Route changed during recording")
            if (len(segment.path) < 2 or math.dist(segment.path[0].xz, current.start(index)) > SITE_RADIUS
                    or math.dist(segment.path[-1].xz, segment.site) > SITE_RADIUS):
                raise ValueError("Recording does not connect the selected sites")
            if index < len(current.sites) and math.dist(current.sites[index], segment.site) > SAME_SITE:
                raise ValueError("Recording ends at a different spawn")
            if any(i != index and math.dist(p, segment.site) <= SAME_SITE for i, p in enumerate(current.sites)):
                raise ValueError("Repeated spawn")
            site = current.sites[index] if index < len(current.sites) else _xz(segment.site)
            if math.dist(segment.path[-1].xz, site) > SITE_RADIUS:
                raise ValueError("Recording does not reach the original spawn")
            _write_lines(current.directory / f"{index + 1:04}.jsonl",
                         chain([{"site": site}], (p.dump() for p in segment.path)))
            return replace(current, sites=(*current.sites, site)) if index == len(current.sites) else current


route_store = KiboRouteStore()
