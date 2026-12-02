"""探索度面板中的像素奇波。以底座两端定位，列表滚动时行高和裁剪位置可以变化。"""

from dataclasses import dataclass

import cv2
import numpy as np

from src.image.team_portraits import valid_frame


@dataclass(frozen=True, eq=False)
class KiboPortrait:
    image: np.ndarray
    center: tuple[int, int]  # 原始客户区坐标


@dataclass(frozen=True, eq=False)
class KiboPanel:
    portraits: tuple[KiboPortrait, ...]
    scroll_center: tuple[int, int]
    thumbnail: np.ndarray  # 仅列表内容，用于判断是否已滚到边界


# 将右侧三分之一面板还原到 1920×1080 布局。普通底座宽 96px，特殊奇波宽 132px。
PORTRAIT_SIZE = (104, 112)
TAGGED_SIZE = (104, 123)
MATCH_THRESHOLD = 0.94


def _list_bounds(panel):
    # 展开时第一栏为左深褐、右橙色的标题条。收起奇波或打开其他栏目时此处是浅色。
    left = panel[310:364, 64:78].mean(axis=1)
    right = panel[310:364, 535:552].mean(axis=1)
    header = np.flatnonzero((left[:, 2] < 115) & (left[:, 0] < 95)
                            & (right[:, 2] > 180) & (right[:, 2] - right[:, 0] > 105))
    if len(header) < 20:
        return None
    top = 310 + int(header[-1]) + 5
    # 后续折叠栏的淡金色右端随栏目数量上下移动。列表与下一条标题间有留白。
    edge = panel[top:1040, 552:571].mean(axis=1)
    following = np.flatnonzero((edge[:, 2] > 240) & (edge[:, 1] > 200)
                               & (edge[:, 2] - edge[:, 0] > 54))
    bottom = top + int(following[0]) - 19 if following.size else 1027
    return (top, bottom) if bottom - top > 100 else None


def _tooltip_boxes(listing):
    white = cv2.inRange(listing, (242, 242, 242), (255, 255, 255))
    contours, _ = cv2.findContours(white, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if w >= 92 and h >= 24 and w > 1.45 * h and cv2.contourArea(contour) > 0.65 * w * h:
            boxes.append((x, y, x + w, y + h))
    return boxes


def _read_tile(listing, ink, rect, tooltips):
    x, y, w, h = rect
    if not (90 <= w <= 104 or 124 <= w <= 142) or h < w * 0.48:
        return None
    tile_ink = ink[y:y + h, x:x + w]
    # 立体底座两端处于同一水平线上。头顶、翅膀或半截底座不构成这个锚点。
    rim = np.flatnonzero((tile_ink[:, 1:5].mean(axis=1) >= 0.75)
                         & (tile_ink[:, -5:-1].mean(axis=1) >= 0.75))
    if len(rim) < 5 or not 0.04 * w < h - rim[-1] < 0.32 * w:
        return None
    pixels = listing[y:y + h, x:x + w][tile_ink != 0].astype(np.int16)
    # “???”剪影连底座都使用同一种灰色。未星结但能追踪的深色奇波仍有像素纹理。
    if np.mean(np.max(np.abs(pixels - (94, 91, 87)), axis=1) < 14) > 0.72:
        return None
    base = y + int(rim[-1])
    cx = x + w // 2
    x1, x2 = cx - round(w * 0.56), cx + round(w * 0.56)
    y1, y2 = min(y - 2, base - round(w * 0.95)), base + round(w * 0.24)
    if x1 < 0 or x2 > listing.shape[1] or y <= 6 or y2 > listing.shape[0] - 4:
        return None
    if any(x < right + 2 and x + w > left - 2 and y < bottom + 3 and y2 > top - 2
           for left, top, right, bottom in tooltips):
        return None
    size = PORTRAIT_SIZE
    badge = listing[base + 5:y2, cx - 30:cx + 30].astype(np.int16)
    if (np.max(np.abs(badge - (125, 132, 211)), axis=2) < 18).mean() > 0.16:
        # 未星结的红色标签盖住底座尖端。保留整个标签，匹配时只用上方的奇波。
        y2 += round(0.12 * w)
        size = TAGGED_SIZE
        if y2 > listing.shape[0] - 3:
            return None
    crop = listing[max(0, y1):y2, x1:x2]
    if y1 < 0:
        # 矮小奇波的完整轮廓可见，但头像上方的空白已滚出。边缘有图案时仍丢弃。
        if ink[:7, x1:x2].any():
            return None
        crop = cv2.copyMakeBorder(crop, -y1, 0, 0, 0, cv2.BORDER_REPLICATE)
    return cx, base, cv2.resize(crop, size, interpolation=cv2.INTER_AREA)


def read_kibo_panel(frame: np.ndarray | None) -> KiboPanel | None:
    """区分非奇波页面和空列表。只返回当前帧内完整、已发现的头像，按游戏行列排序。"""
    if not valid_frame(frame):
        return None
    height, width = frame.shape[:2]
    left = round(width * 2 / 3)
    panel = cv2.resize(frame[:, left:, :3], (640, 1080), interpolation=cv2.INTER_AREA)
    bounds = _list_bounds(panel)
    if bounds is None:
        return None
    top, bottom = bounds
    listing = panel[top:bottom, 54:592]
    gray = cv2.cvtColor(listing, cv2.COLOR_BGR2GRAY)
    ink = (gray < 140).astype(np.uint8)
    contours, _ = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    tooltips = _tooltip_boxes(listing)
    tiles = [tile for c in contours
             if (tile := _read_tile(listing, ink, cv2.boundingRect(c), tooltips)) is not None]
    tiles.sort(key=lambda tile: tile[1])
    portraits = []
    while tiles:
        row = [tile for tile in tiles if tile[1] <= tiles[0][1] + 4]
        for cx, base, image in sorted(row, key=lambda tile: tile[0]):
            center = (round((1280 + 54 + cx) * width / 1920), round((top + base - 27) * height / 1080))
            portraits.append(KiboPortrait(image, center))
        tiles = tiles[len(row):]
    return KiboPanel(tuple(portraits), (round(width * 0.85), round((top + bottom) * height / 2160)),
                     cv2.resize(gray, (48, 48), interpolation=cv2.INTER_AREA))


def kibo_descriptor(image: np.ndarray) -> np.ndarray:
    """对齐后的奇波彩色像素，去掉公用底座和标签，可直接用点积算归一化相关系数。"""
    body = image[5:83, 8:-8]
    if image.shape[0] == TAGGED_SIZE[1]:
        # 未星结时游戏将精灵压暗至约 52%，格子背景保持原亮度。
        body = body.copy()
        sprite = body.max(axis=2) < 144
        body[sprite] = np.clip(body[sprite] / 0.523, 0, 255).astype(np.uint8)
    small = cv2.resize(body, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    small = cv2.GaussianBlur(small, (3, 3), 0.7)
    small -= small.mean(axis=(0, 1))
    return small.ravel() / max(1.0, np.linalg.norm(small))
