"""区域底图、传送点和游戏水平坐标系。所有 pixel 坐标均为原始底图像素。"""

import json
import math
from dataclasses import dataclass
from functools import cache
from pathlib import Path

MAP_DIRECTORY = Path(__file__).resolve().parents[2] / "assets" / "map"


@dataclass(frozen=True, slots=True)
class MapProjection:
    width: int
    height: int
    scene_width: float
    scene_height: float
    offset_x: float
    offset_z: float
    rotation_deg: float

    @property
    def scale(self) -> float:
        return self.width / self.scene_width

    def world_to_pixel(self, world_x: float, world_z: float) -> tuple[float, float]:
        dx, dz = world_x - self.offset_x, world_z - self.offset_z
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return (self.width / 2 + self.scale * (c * dx + s * dz), self.height / 2 - self.scale * (c * dz - s * dx))

    def pixel_to_world(self, px: float, py: float) -> tuple[float, float]:
        rx, rz = (px - self.width / 2) / self.scale, (self.height / 2 - py) / self.scale
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return self.offset_x + c * rx - s * rz, self.offset_z + s * rx + c * rz


@dataclass(frozen=True, slots=True)
class Waypoint:
    id: int
    name: str
    category: str
    pixel: tuple[float, float]
    target_scene_id: int
    spawn_xz: tuple[float, float] | None


@dataclass(frozen=True, slots=True)
class MapArea:
    id: int
    name: str
    scene_id: int
    is_home: bool
    projection: MapProjection
    reference: Path
    waypoints: tuple[Waypoint, ...]

    def waypoint(self, key: int | str) -> Waypoint:
        matches = [p for p in self.waypoints if key in (p.id, p.name)]
        if len(matches) != 1:
            raise ValueError(f"Expected one waypoint {key!r} on map {self.id}, found {len(matches)}")
        return matches[0]


@cache
def map_catalog() -> dict[int, MapArea]:
    areas = {}
    for path in sorted(MAP_DIRECTORY.glob("*/map.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        projection = MapProjection(
            data["width"], data["height"], *data["scene_size"], *data["map_offset"], data["map_rotation"]
        )
        points = []
        for point in data["teleports"]:
            spawn = point.get("spawn_world_pos")
            points.append(
                Waypoint(
                    point["id"],
                    point["name"],
                    point["category"],
                    tuple(point["pixel"]),
                    point.get("target_scene_id", data["scene_id"]),
                    (spawn[0], spawn[2]) if spawn else None,
                )
            )
        area = MapArea(
            data["area_id"],
            data["name"],
            data["scene_id"],
            data["is_home"],
            projection,
            path.parent / "reference.jpg",
            tuple(points),
        )
        areas[area.id] = area
    return areas
