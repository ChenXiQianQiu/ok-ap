"""探索度详情、场景追踪头像和野外特殊奇波提示。识别坐标以 960×540 为基准。"""

from dataclasses import dataclass

import cv2
import numpy as np

from src.image.map_location import player_arrow


def hunt_view(frame):
    return cv2.resize(frame[:, :, :3], (960, 540), interpolation=cv2.INTER_AREA)


_LOCK_Y, _LOCK_X = np.ogrid[-11:12, -11:12]
_LOCK_RADIUS2 = _LOCK_X**2 + _LOCK_Y**2
_LOCK_HALO = (_LOCK_RADIUS2 >= 9) & (_LOCK_RADIUS2 <= 49)
_LOCK_OUTSIDE = _LOCK_RADIUS2 >= 100


def has_kibo_target_lock(frame):
    """The white lock-on star has a red glow even on a neutral Kibo with no health bar."""
    if frame is None:
        return False
    view = hunt_view(frame)
    field = view[48:465, 108:850]
    white = cv2.inRange(field, (189, 205, 245), (255, 255, 255))
    _, _, stats, centers = cv2.connectedComponentsWithStats(white)
    for (_, _, w, h, area), (cx, cy) in zip(stats[1:], centers[1:]):
        if not (3 <= w <= 10 and 3 <= h <= 10 and 7 <= area <= 42):
            continue
        x, y = round(cx) + 108, round(cy) + 48
        b, g, r = view[y-11:y+12, x-11:x+12].astype(np.int16).transpose(2, 0, 1)
        # A blue-purple body can tint the halo while its red light still peaks at the star.
        red = r - np.maximum((b + g) // 2, g)
        halo = red[_LOCK_HALO]
        if np.mean(halo > 22) < 0.70 or np.median((g - b)[_LOCK_HALO]) > 26:
            continue
        if np.median(halo) - np.median(red[_LOCK_OUTSIDE]) > 24:
            return True
    return False


def _pin_ring(view, x, y):
    ring = cv2.cvtColor(view[y-27:y+28, x-27:x+28], cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(ring, (8, 12, 142), (46, 204, 255))
    angles = np.arange(24) * (2 * np.pi / 24)
    radii = np.arange(14, 27)[:, None]
    rows = np.rint(27 + radii * np.sin(angles)).astype(int)
    cols = np.rint(27 + radii * np.cos(angles)).astype(int)
    return gold[rows, cols] != 0


def _centered_pin_halo(view):
    # The animated ring becomes pale over water. Its narrow brightness peak
    # remains visible along a common radius outside the player arrow.
    gray = cv2.cvtColor(view[240:301, 450:511], cv2.COLOR_BGR2GRAY).astype(np.float32)
    angles = np.arange(36) * (2 * np.pi / 36)
    radii = np.arange(10, 31)[:, None]
    xs = np.float32(30 + radii * np.cos(angles))
    ys = np.float32(30 + radii * np.sin(angles))
    samples = cv2.remap(gray, xs, ys, cv2.INTER_LINEAR)
    contrast = samples[3:-3] - np.maximum(samples[:-6], samples[6:])
    return (contrast > 10).sum(axis=1).max() >= 20


@dataclass
class TrackedKiboIcon:
    """从游戏刚确认的详情读取同一只奇波的地图头像，仅在本次追踪中使用。"""

    portrait: np.ndarray
    map_center: tuple[float, float]  # 客户区比例，可由 MapView 转到世界坐标。

    @classmethod
    def from_detail(cls, frame):
        view = hunt_view(frame)
        # 详情标题的小头像与选中的圆形地图标记使用同一张脸，两处大小不同。
        title = view[27:37, 734:744]
        if title.std(axis=(0, 1)).max() < 9:
            return None
        terrain = view[46:481, 32:704]
        best = None
        for size in (13, 14, 15):
            face = cv2.resize(title, (size, size), interpolation=cv2.INTER_CUBIC)
            scores = cv2.matchTemplate(terrain, face, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if best is None or score > best[0]:
                best = score, x + size // 2 + 32, y + size // 2 + 46
        score, x, y = best
        # 地图通常将选中的图标置于正中，滑入的详情卡可能使标题人脸偏移几个像素。
        if abs(x - 480) <= 7 and abs(y - 270) <= 7:
            x, y = 480, 270
        if score >= 0.77 and _pin_ring(view, x, y).any(axis=0).sum() >= 16:
            return cls(view[y-7:y+7, x-7:x+7].copy(), (x / 960, y / 540))

        # At the spawn the player arrow can cover half the selected portrait.
        # Verify the centered selection ring and match only the pixels still
        # visible around the arrow, then use the clean face from the header.
        if not _centered_pin_halo(view):
            return None
        arrow = player_arrow(frame[:, :, :3])
        if arrow is None:
            return None
        dx = arrow[0] * 960 / frame.shape[1] - 480
        dy = arrow[1] * 540 / frame.shape[0] - 270
        if np.hypot(dx, dy) > 15:
            return None
        face = cv2.resize(title, (14, 14), interpolation=cv2.INTER_LINEAR)
        center = view[261:279, 471:489]
        warm = cv2.inRange(cv2.cvtColor(center, cv2.COLOR_BGR2HSV), (4, 70, 120), (42, 255, 255))
        outline = cv2.dilate(warm, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        visible = cv2.bitwise_not(outline)[2:-2, 2:-2]
        if np.count_nonzero(visible) < 24:
            return None
        search = cv2.copyMakeBorder(face, 2, 2, 2, 2, cv2.BORDER_REPLICATE)
        scores = cv2.matchTemplate(search, center[2:-2, 2:-2], cv2.TM_CCOEFF_NORMED, mask=visible)
        if not np.any(np.isfinite(scores) & (scores >= 0.68)):
            return None
        return cls(face, (0.5, 0.5))

    def find(self, view):
        # 排除小地图和队伍头像。场景标记随镜头移动，屏外目标也会钳在这片范围内。
        field = view[51:476, 113:845]
        scores = cv2.matchTemplate(field, self.portrait, cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < 0.76:
            return None
        return x + 120, y + 58


def _compact_badge_body(hsv, x, y, scale):
    """Both ears and the body form a bounded blue-purple silhouette above the base."""
    radius = round(22 * scale)
    left, top = max(0, x-radius), max(0, y-radius)
    crop = hsv[top:y+radius+1, left:x+radius+1]
    cool = cv2.inRange(crop, (94, 16, 145), (169, 255, 255))
    for bx, by, width, height, area in cv2.connectedComponentsWithStats(cool)[2][1:]:
        dx, dy = bx + left - x, by + top - y
        if (-18*scale <= dx <= -5*scale and -12*scale <= dy <= -scale
                and -scale <= dx+width <= 9*scale and 5*scale <= dy+height <= 17*scale
                and area >= 0.42 * width * height):
            return True
    return False


def special_kibo_markers(view, *, full_field=False):
    """检测野外和小地图上共用的稀有标记：蓝紫双耳、蓝色身体、金色底座和右上星芒。"""
    hsv = cv2.cvtColor(view, cv2.COLOR_BGR2HSV)
    purple = cv2.inRange(hsv, (128, 18, 150), (167, 163, 255))
    blue = cv2.inRange(hsv, (99, 17, 166), (128, 174, 255))
    gold = cv2.inRange(hsv, (11, 24, 145), (46, 177, 255))
    pale = cv2.inRange(hsv, (0, 0, 193), (179, 57, 255))
    field = (14, 12, 947, 519) if full_field else (110, 52, 843, 478)
    for x0, y0, x1, y1, scales in ((21, 11, 119, 111, (0.55, 0.70)),
                                    (*field, (0.85, 1.0, 1.18))):
        components = cv2.connectedComponentsWithStats(purple[y0:y1, x0:x1])
        for (_, _, w, h, area), (cx, cy) in zip(components[2][1:], components[3][1:]):
            if not (2 <= w <= 13 and 2 <= h <= 16 and 4 <= area <= 100):
                continue
            for scale in scales:
                # 以右耳为锚点按同一缩放采样，容许游戏发光动画和不同背景透过图标。
                def ink(mask, dx, dy, radius):
                    px = x0 + round(cx + dx * scale)
                    py = y0 + round(cy + dy * scale)
                    r = max(1, round(radius * scale))
                    return mask[py-r:py+r+1, px-r:px+r+1].mean() / 255

                # The left ear rises above the purple one. Lit grass can mimic the
                # body, glint and amber base without a blue tip in this position.
                if (ink(blue, -5, -1, 2) > 0.40 and ink(blue, -8, -5, 2) > 0.24
                        and ink(blue, -4, 6, 2) > 0.36
                        and ink(gold, -4, 12, 2) > 0.38
                        and ink(pale, -4, 3, 2) > 0.22
                        and ink(gold, 4, -4, 2) > 0.10
                        and _compact_badge_body(hsv, round(cx)+x0, round(cy)+y0, scale)):
                    yield round(cx) + x0, round(cy) + y0
                    break


def shiny_badge_rim(view, x, y):
    """Check the lower-left glint and the cool seam above the badge's amber base."""
    scale = 0.65 if x < 119 and y < 111 else 1.0
    glint = view[y+round(7*scale):y+round(15*scale), max(0, x-round(17*scale)):x-round(9*scale)]
    if not glint.size:
        return False
    gold = cv2.inRange(cv2.cvtColor(glint, cv2.COLOR_BGR2HSV), (8, 18, 145), (46, 188, 255))
    if np.count_nonzero(gold) < 0.15 * gold.size:
        return False
    body = view[y-round(6*scale):y+round(9*scale), x-round(14*scale):x+1]
    blue = cv2.inRange(cv2.cvtColor(body, cv2.COLOR_BGR2HSV), (97, 22, 175), (149, 195, 255))
    if np.count_nonzero(blue) < 0.20 * blue.size:
        return False
    patch = view[y:y+21, x-11:x+2]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)
    cool = (hue >= 69) & (hue <= 118) & (sat >= 12) & (val >= 205)
    amber = (hue >= 8) & (hue <= 38) & (sat >= 40) & (val >= 165)
    cool_rows = cool.sum(axis=1)
    amber_rows = amber.sum(axis=1)
    has_seam = False
    for row in range(5, len(patch)-3):
        if amber_rows[row] >= 4 and max(cool_rows[row-4:row]) >= 4:
            has_seam = True
            if min(amber_rows[row+2:min(row+7, len(patch))]) <= 2:
                return True
    # The discovery halo can merge with the base. From the right ear, shift
    # to the badge centre and check that the gold ends outside a common radius.
    cx, cy = x - 3, y + 2
    if has_seam and 27 <= cx < view.shape[1] - 27 and 27 <= cy < view.shape[0] - 27:
        ring = _pin_ring(view, cx, cy)
        return bool(np.any((ring[:-6] & ~ring[6:]).sum(axis=1) >= 18))
    return False


def special_kibo_alert(view):
    """角色身边的短暂发现提示：薄荷色圆环内有白色底和红色感叹号。"""
    field = view[55:435, 195:767]
    hsv = cv2.cvtColor(field, cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)
    red = (((hue < 9) | (hue > 171)) & (sat > 52) & (val > 138)).astype(np.uint8)
    mint = (hue >= 60) & (hue <= 102) & (sat > 32) & (val > 145)
    white = (sat < 63) & (val > 195)
    angles = np.arange(24) * (2 * np.pi / 24)
    for x, y, w, h, _ in cv2.connectedComponentsWithStats(red)[2][1:]:
        if not (1 <= w <= 8 and 4 <= h <= 18 and 1.5 * w <= h <= 7 * w):
            continue
        cx, cy = x + w // 2, y + round(0.72 * h)
        if min(cx, cy, field.shape[1] - cx, field.shape[0] - cy) < 3 * h:
            continue
        if white[cy-h//2:cy+h//2+1, cx-h//2:cx+h//2+1].mean() < 0.43:
            continue
        radii = np.arange(1.35 * h, 2.85 * h, 0.8)[:, None]
        rows = np.rint(cy + radii * np.sin(angles)).astype(int)
        cols = np.rint(cx + radii * np.cos(angles)).astype(int)
        samples = mint[rows, cols]
        rings = samples.mean(axis=1)
        if rings[0] >= 0.45 or rings[-1] >= 0.5:
            continue
        # Sky around the rider can cover a large arc. Require both edges of
        # the mint band on at least a third of the rays at the same radius.
        bounded = samples & ~samples[0] & ~samples[-1]
        if np.any((rings > 0.70) & (bounded.sum(axis=1) >= 8)):
            return True
    return False
