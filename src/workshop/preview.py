"""Validate recorded segments and render a map preview from their world coordinates."""

import math
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from src.data.game_map import MapArea, map_catalog
from src.data.map_images import cached_map
from src.route.store import RouteStore


def patrol_summary(files, *, draw_cover=False):
    from src.patrol.store import Patrol

    if "patrol.json" not in files or "route.json" in files:
        raise ValueError("Expected patrol.json for a patrol")
    plan = Patrol.parse(Path("."), files["patrol.json"])
    if not plan.points:
        raise ValueError("A shared patrol needs at least one point")
    waypoint = plan.area.waypoint(plan.waypoint_id)
    summary = {"area": plan.area_id, "area_name": plan.area.name, "waypoint": waypoint.id,
               "waypoint_name": waypoint.name, "segments": len(plan.points), "length_m": round(plan.distance),
               "flying": True, "type": "patrol"}
    if not draw_cover:
        return summary, None
    from src.patrol.progress import map_image

    output = BytesIO()
    map_image(plan, size=(960, 540)).save(output, format="WEBP", quality=87)
    return summary, output.getvalue()


def route_summary(folder: Path, *, draw_cover: bool = False) -> tuple[dict, bytes | None]:
    try:
        route = RouteStore(folder.parent).load(folder.name)
    except KeyError as exc:
        raise ValueError(f"Unknown route area or missing field: {exc}") from exc
    if not route.points:
        raise ValueError("A shared route needs at least one segment")
    area = map_catalog()[route.area_id]
    waypoint = area.waypoint(route.waypoint_id)
    distance = 0.0
    flying = False
    previous = route.origin
    points = []
    for index in range(len(route.points)):
        for pose in route.segment(index):
            if pose.scene:
                with Image.open(BytesIO(pose.scene), formats=("JPEG", "PNG", "WEBP")) as image:
                    if image.size != (480, 270):
                        raise ValueError(f"Invalid flight reference in segment {index + 1}")
                    image.load()
            distance += math.dist(previous, pose.xz)
            previous = pose.xz
            flying |= pose.flying
            if draw_cover:
                points.append(area.projection.world_to_pixel(*pose.xz))

    if not math.isfinite(distance):
        raise ValueError("Invalid route distance")
    summary = {
        "area": area.id,
        "area_name": area.name,
        "waypoint": waypoint.id,
        "waypoint_name": waypoint.name,
        "segments": len(route.points),
        "length_m": round(distance),
        "flying": flying,
        "type": route.type_id,
    }
    if not draw_cover:
        return summary, None
    stops = [area.projection.world_to_pixel(*point.xz) for point in route.points]
    return summary, _map_cover(area, points, stops)


def _map_cover(area: MapArea, points, stops) -> bytes:
    # The locator image is downsampled. Fit the track in the original map coordinate system.
    xs, ys = zip(*points, strict=True)
    width, height = 1920, 1080
    scale = max((max(xs) - min(xs)) / (width - 220), (max(ys) - min(ys)) / (height - 180), 0.25)
    left = (min(xs) + max(xs) - width * scale) / 2
    top = (min(ys) + max(ys) - height * scale) / 2

    def position(point):
        return round((point[0] - left) / scale), round((point[1] - top) / scale)

    base = cached_map(area)
    if base is None:
        with Image.open(area.reference) as reference:
            base = reference.convert("L")
    sx, sy = base.width / area.projection.width, base.height / area.projection.height
    transform = (sx * scale, 0, sx * left, 0, sy * scale, sy * top)
    image = base.transform((width, height), Image.Transform.AFFINE, transform,
                           Image.Resampling.BICUBIC, fillcolor=0 if base.mode == "L" else "#142d40")
    if image.mode == "L":
        image = ImageOps.colorize(image, "#142d40", "#e7e8bb", "#587d6a")
    draw = ImageDraw.Draw(image)
    path = [position(point) for point in points]
    draw.line(path, "#102033", width=22, joint="curve")
    draw.line(path, "#65f7f2", width=12, joint="curve")
    for stop in stops:
        draw.circle(position(stop), 14, fill="white", outline="#102033", width=5)
    draw.circle(path[-1], 26, fill="#ffb34c", outline="#102033", width=6)
    draw.circle(path[0], 22, fill="#56ff9b", outline="#102033", width=6)
    output = BytesIO()
    image.resize((960, 540), Image.Resampling.LANCZOS).save(output, format="WEBP", quality=87)
    return output.getvalue()
