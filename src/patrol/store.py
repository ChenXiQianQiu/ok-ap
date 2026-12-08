"""Editable world-space flight plans. No recording or Python execution is needed to browse them."""

import json
import math
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile

from src.core.user_data import PATROL_DIR
from src.data.game_map import map_catalog
from src.workshop import store as workshop


def departures(area):
    return tuple(p for p in area.waypoints if p.spawn_xz is not None and p.target_scene_id == area.scene_id)


@dataclass(frozen=True)
class PatrolPoint:
    x: float
    z: float
    height: float = 0
    options: dict = field(default_factory=dict)

    @property
    def xz(self):
        return self.x, self.z


@dataclass(frozen=True)
class Patrol:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    points: tuple[PatrolPoint, ...] = ()
    options: dict = field(default_factory=dict)
    start_height: float | None = None

    @property
    def area(self):
        return map_catalog()[self.area_id]

    @property
    def origin(self):
        return self.area.waypoint(self.waypoint_id).spawn_xz

    @property
    def path(self):
        return (self.origin, *(p.xz for p in self.points))

    def document(self):
        doc = {"version": 1, "name": self.name, "area": self.area_id, "waypoint": self.waypoint_id,
               "points": [asdict(p) for p in self.points], "options": self.options}
        if self.start_height is not None:
            doc["start_height"] = self.start_height
        return doc

    @classmethod
    def parse(cls, directory, data):
        doc = json.loads(data)
        if (not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != 1
                or not isinstance(doc.get("name"), str) or not doc["name"].strip()
                or type(doc.get("area")) is not int or doc["area"] not in map_catalog()
                or type(doc.get("waypoint")) is not int or not isinstance(doc.get("points"), list)
                or not isinstance(doc.get("options", {}), dict)):
            raise ValueError("Invalid patrol.json")
        area = map_catalog()[doc["area"]]
        start_height = doc.get("start_height")
        if "start_height" in doc and (type(start_height) not in (int, float) or not -1000 <= start_height <= 1000):
            raise ValueError("Invalid patrol start height")
        interval = doc.get("options", {}).get("switch_interval", 0)
        if type(interval) not in (int, float) or not 0 <= interval <= 3600:
            raise ValueError("Invalid patrol switch interval")
        if area.waypoint(doc["waypoint"]) not in departures(area):
            raise ValueError("Patrol needs a local teleport with a known arrival position")
        projection = area.projection
        points = []
        for index, row in enumerate(doc["points"], 1):
            if (not isinstance(row, dict) or not isinstance(row.get("options", {}), dict)
                    or not all(type(n) in (int, float) and -1e9 < n < 1e9
                               for n in (row.get("x"), row.get("z"), row.get("height", 0)))):
                raise ValueError(f"Invalid patrol point {index}")
            point = PatrolPoint(row["x"], row["z"], row.get("height", 0), row.get("options", {}))
            x, y = projection.world_to_pixel(*point.xz)
            if not (0 <= x < projection.width and 0 <= y < projection.height and abs(point.height) <= 1000):
                raise ValueError(f"Patrol point {index} outside map or height range")
            points.append(point)
        json.dumps(doc, allow_nan=False)
        return cls(directory, doc["name"], area.id, doc["waypoint"], tuple(points), doc.get("options", {}), start_height)

    @property
    def distance(self):
        return sum(math.dist(a, b) for a, b in pairwise(self.path))


class PatrolStore:
    _lock = RLock()

    def __init__(self, directory=PATROL_DIR):
        self.directory = Path(directory)

    def folder(self, key):
        if not isinstance(key, str) or not key.strip() or key in (".", "..") or Path(key).name != key:
            raise ValueError("Invalid patrol directory")
        folder = self.directory / key
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("Invalid patrol directory")
        return folder

    def folders(self):
        return sorted(p.parent.name for p in self.directory.glob("*/patrol.json"))

    def load(self, key):
        folder = self.folder(key)
        with self._lock:
            plan = Patrol.parse(folder, (folder / "patrol.json").read_bytes())
            meta = folder / "meta.py"
            if not meta.exists():
                if workshop.managed(folder):
                    raise FileNotFoundError(meta)
                template = Path(__file__).with_name("default_meta.py").read_bytes()
                try:
                    with meta.open("xb") as stream:
                        stream.write(template)
                except FileExistsError:
                    pass
            return plan

    def _write(self, plan):
        data = json.dumps(plan.document(), ensure_ascii=False, allow_nan=False, indent=2).encode()
        checked = Patrol.parse(plan.directory, data)
        workshop.atomic_write(plan.directory / "patrol.json", data)
        return checked

    def create(self, name, area_id, waypoint_id):
        folder = self.folder(str(uuid4()))
        with self._lock:
            self._write(Patrol(folder, name.strip(), area_id, waypoint_id))
            return self.load(folder.name)

    def update(self, plan, **changes):
        folder = self.folder(plan.directory.name)
        with workshop.editing(folder), self._lock:
            if self.load(folder.name) != plan:
                raise ValueError("Patrol changed while editing. Reload it before saving.")
            return self._write(replace(plan, **changes))

    def delete(self, plan):
        folder = self.folder(plan.directory.name)
        with self._lock:
            if workshop.managed(folder):
                raise workshop.error(workshop.UNINSTALL)
            if self.load(folder.name) != plan:
                raise ValueError("Patrol changed while editing")
            directory = QFile(str(folder.resolve(strict=True)))
            if not directory.moveToTrash():
                raise OSError(directory.errorString())


patrol_store = PatrolStore()
