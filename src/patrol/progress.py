"""One immutable GUI snapshot per update. Only the executor writes the track and report."""

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont, ImageOps

from src.core.user_data import REPORTS_DIR
from src.data.map_images import cached_map
from src.patrol.store import Patrol
from src.workshop.store import atomic_write

DONE = "#40e39c"
CURRENT = "#ffad39"
PENDING = "#c9e2ff"
PLAYER = "#12dfff"
SHINY = "#ffe04d"
SIGHTING = "#ff94da"
INK = "#112234"


@dataclass(frozen=True)
class Discovery:
    xz: tuple[float, float]
    source: str
    segment: int
    seconds: float


@dataclass(frozen=True)
class Progress:
    plan: Patrol
    state: str
    segment: int | None
    completed: frozenset[int]
    position: tuple[float, float] | None
    discoveries: tuple[Discovery, ...]
    remaining: float | None
    report: Path | None = None
    error: str = ""


def marker_position(locator, x, y):
    # Detector coordinates are the right ear in a 960x540 view. The HUD registration
    # uses a 137px square centered at (145,123) in a 1920x1080 client.
    dx, dy = 2 * (x - 2.6) - 145, 2 * (y + 1.3) - 123
    if math.hypot(dx, dy) > 68 or not locator.scale:
        return locator.position, "sighting"
    projection = locator.area.projection
    px, py = projection.world_to_pixel(*locator.position)
    scale = locator.scale / locator.ratio
    x, y = px + dx * scale, py + dy * scale
    if not (0 <= x < projection.width and 0 <= y < projection.height):
        return locator.position, "sighting"
    return projection.pixel_to_world(x, y), "minimap"


class Discoveries:
    def __init__(self):
        self.items = []
        self.last_seen = {}

    def add(self, xz, source, segment, seconds):
        """Merge repeated HUD frames and refine a recent field sighting when its map icon appears."""
        nearest = None
        for index, item in enumerate(self.items):
            distance = math.dist(item.xz, xz)
            recent = seconds - self.last_seen[index] < 4
            if item.source == source == "minimap":
                match = distance <= 7
            elif item.source == source:
                match = distance <= 10 or recent
            else:
                match = recent and distance < 65
            if match and (nearest is None or distance < nearest[0]):
                nearest = distance, index
        found = Discovery(tuple(xz), source, segment, round(seconds, 2))
        if nearest is None:
            self.last_seen[len(self.items)] = seconds
            self.items.append(found)
            return found
        index = nearest[1]
        self.last_seen[index] = seconds
        if source == "minimap" and self.items[index].source == "sighting":
            self.items[index] = found
            return found
        return None


def terrain(area):
    with Image.open(area.reference) as reference:
        return ImageOps.colorize(reference.convert("L"), "#142d40", "#e7e8bb", "#587d6a")


def map_image(plan, *, progress=None, track=(), size=(1920, 1080)):
    """Fit the plan, actual flight and numbered discoveries in one portable map."""
    projection = plan.area.projection
    discoveries = progress.discoveries if progress else ()
    path = plan.path
    extent = [*path, *track, *(d.xz for d in discoveries)]
    xs, ys = zip(*(projection.world_to_pixel(*p) for p in extent), strict=True)
    width, height = size
    scale = max((max(xs) - min(xs)) / (width - 140), (max(ys) - min(ys)) / (height - 140),
                45 * projection.scale / height)
    left = (min(xs) + max(xs) - width * scale) / 2
    top = (min(ys) + max(ys) - height * scale) / 2

    def screen(xz):
        x, y = projection.world_to_pixel(*xz)
        return round((x - left) / scale), round((y - top) / scale)

    base = cached_map(plan.area) or terrain(plan.area)
    sx, sy = base.width / projection.width, base.height / projection.height
    image = base.transform(size, Image.Transform.AFFINE, (sx*scale, 0, sx*left, 0, sy*scale, sy*top),
                           Image.Resampling.BICUBIC, fillcolor=INK)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=22)
    coords = list(map(screen, path))
    for i, end in enumerate(coords[1:]):
        color = PENDING
        if progress:
            if i in progress.completed:
                color = DONE
            elif i == progress.segment:
                color = CURRENT
        draw.line([coords[i], end], INK, width=10)
        draw.line([coords[i], end], color, width=6)
    if len(track) > 1:
        draw.line(list(map(screen, track)), PLAYER, width=3)
    for i, xy in enumerate(coords):
        draw.circle(xy, 18, fill=DONE if not i else "white", outline=INK, width=2)
        draw.text(xy, str(i) if i else "S", font=font, anchor="mm", fill=INK)
    if progress and progress.position:
        draw.circle(screen(progress.position), 8, fill=PLAYER, outline=INK, width=2)
    for i, item in enumerate(discoveries, 1):
        x, y = screen(item.xz)
        color = SHINY if item.source == "minimap" else SIGHTING
        star = []
        for j in range(10):
            radius = 21 if j % 2 == 0 else 10
            star.append((x + math.sin(j*math.pi/5)*radius, y - math.cos(j*math.pi/5)*radius))
        draw.polygon(star, fill=color, outline=INK, width=2)
        draw.text((x+18, y-18), str(i), font=font, fill=color, stroke_width=3, stroke_fill=INK)
    return image


def save_report(progress, started, seconds, track, *, root=REPORTS_DIR / "patrol"):
    folder = root / f"{started:%Y%m%d-%H%M%S}-{uuid4().hex[:8]}"
    doc = {"patrol": progress.plan.document(), "started": started.isoformat(),
           "finished": datetime.now().astimezone().isoformat(), "active_seconds": round(seconds, 2),
           "status": progress.state, "error": progress.error, "position": progress.position,
           "completed_segments": [i+1 for i in sorted(progress.completed)],
           "current_segment": None if progress.segment is None else progress.segment+1,
           "discoveries": [asdict(d) for d in progress.discoveries], "track": track, "map": "map.png"}
    output = BytesIO()
    map_image(progress.plan, progress=progress, track=track).save(output, format="PNG")
    atomic_write(folder / "map.png", output.getvalue())
    atomic_write(folder / "report.json", json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False).encode())
    return folder
