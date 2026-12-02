"""从地图探索度选择用户注册的奇波，跟随场景追踪，遇到特殊个体即交还控制。"""

import math
import re
from dataclasses import dataclass
from enum import Enum, auto

from ok import TaskDisabledException

from src.combat import META, Combat
from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.map_mixin import KiboNotInDistrict, KiboTrackingUnavailable, MapUnavailableError
from src.data.game_map import MapArea, map_catalog
from src.image.combat_hud import battle_visible
from src.image.kibo_hunt import TrackedKiboIcon, hunt_view, special_kibo_alert, special_kibo_markers
from src.image.map_location import locate_map_view


class SpecialKiboFound(TaskDisabledException):
    """Unwind held keys and the combat scheduler before notifying the user."""


class Approach(Enum):
    NEAR = auto()
    LOST = auto()
    BLOCKED = auto()


@dataclass
class HuntSite:
    area: MapArea
    district: str
    pixel: tuple[float, float]
    icon: TrackedKiboIcon
    needs_travel: bool


class SpecialKiboTask(BaseGameTask):
    combat_class = Combat

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.combat = self.combat_class(self, META)
        self._watching = False
        self._special_frame = None
        self._configure_hunt()

    def _configure_hunt(self):
        self.name = self.tr("自动刷特殊奇波")
        self.description = self.tr("追踪所选奇波，清理普通个体。发现特殊标记时停止并通知。")
        choices = self._choices()
        self.default_config = {"奇波名": next(iter(choices), "")}
        self.config_type = {"奇波名": {"type": "drop_down", "options": list(choices),
                                    "options_provider": self._choices}}

    def _choices(self):
        return {item.uuid: item.name for item in self.registered_kibos()}

    def next_frame(self):
        frame = super().next_frame()
        if self._watching and self._has_special(frame):
            # 复核时不向游戏发输入。一次光效或一帧动画不能结束整轮搜索。
            frame = super().next_frame()
            if self._has_special(frame):
                self._special_frame = frame
                raise SpecialKiboFound()
        return frame

    def _has_special(self, frame):
        view = hunt_view(frame)
        if special_kibo_alert(view):
            return self._map_hud(frame)
        for x, y in special_kibo_markers(view):
            if not self._map_hud(frame):
                return False
            # 小地图用不带文字的缩小图标；场景图标正下方还有自己的米数。
            if (x < 119 and y < 111) or self._distance_label(frame, x-4, y+4) is not None:
                return True
        return False

    def click(self, *args, **kwargs):
        if self._watching and self.combat.state.active:
            self.next_frame()
        return super().click(*args, **kwargs)

    def send_key(self, *args, **kwargs):
        if self._watching and self.combat.state.active:
            self.next_frame()
        return super().send_key(*args, **kwargs)

    def _find_site(self, item):
        # 先从玩家所在大地图的当前分区开始。找到过的分区在清空后仍可重复追踪。
        current = self.open_region_map().area
        areas = map_catalog()
        ids = [self._habitat[0]] if self._habitat else dict.fromkeys((current.id, *areas))
        for area_id in ids:
            if areas[area_id].is_home:
                continue
            try:
                for index, district in enumerate(self.exploration_districts(area_id)):
                    if self._habitat and self._habitat != (area_id, district):
                        continue
                    try:
                        self.track_kibo(item.uuid)
                    except KiboNotInDistrict:
                        continue
                    except KiboTrackingUnavailable:
                        self._habitat = area_id, district
                        return None
                    self._habitat = area_id, district
                    for frame in self.loop(time_out=5, raise_if_time_out=False):
                        icon = TrackedKiboIcon.from_detail(frame)
                        view = locate_map_view(frame, areas[area_id]) if icon else None
                        if view:
                            h, w = frame.shape[:2]
                            pixel = view.screen_to_map(icon.map_center[0] * w, icon.map_center[1] * h)
                            return HuntSite(view.area, district, pixel, icon, current.id != area_id or index != 0)
                    raise MapUnavailableError("Could not locate the selected Kibo on the map")
            except MapUnavailableError as exc:
                self.logger.warning(f"Kibo search on map {area_id}: {exc}")
        return None

    def _travel(self, site):
        area = site.area
        nodes = sorted((p for p in area.waypoints if p.category in ("transfer_node", "sub_transfer_node")
                        and p.spawn_xz is not None and p.target_scene_id == area.scene_id),
                       key=lambda p: math.dist(p.pixel, site.pixel))
        # 跨分区先用对应的星脉节点，不能用时按与目标的距离继续试。
        if site.needs_travel:
            nodes.sort(key=lambda p: not any(site.district in n for n in self._map_names("waypoint", p)))
        tried = self._tried_nodes
        if all(point.id in tried for point in nodes):
            tried.clear()
        for point in nodes:
            if point.id in tried:
                continue
            tried.add(point.id)
            try:
                position = self.teleport_to(area.id, point.id)
            except MapUnavailableError as exc:
                self.logger.warning(f"Kibo travel via {point.name}: {exc}")
                continue
            self.logger.info(f"Kibo travel: {point.name} ({position.x:.1f}, {position.z:.1f})")
            return True
        return False

    def _riding(self, frame):
        words = self.ocr(0.79, 0.525, 0.992, 0.79, frame=frame)
        # Altitude hints can remain after dismounting. The explicit Mount action
        # on the same frame takes precedence over those lingering controls.
        for key, state in (("mount", False), ("flying", True)):
            patterns = self.lang.map_ui.matchers_for_all_locales(key)
            if any(pattern.search(word.name) for word in words for pattern in patterns):
                return state
        return None

    def _set_mounted(self, mounted):
        next_press = 0
        for frame in self.loop(time_out=8, raise_if_time_out=False):
            riding = self._riding(frame)
            if riding is None:
                self.sleep(0.18)
                continue
            if riding == mounted:
                return True
            if self.active_time() >= next_press:
                self.send_key("t", down_time=0.09, after_sleep=0.55)
                next_press = self.active_time() + 2
        return False

    def _move(self, keys, duration):
        held = []
        try:
            for key in keys:
                self.send_key_down(key)
                held.append(key)
            for _ in self.loop(time_out=duration, raise_if_time_out=False):
                self.sleep(0.12)
        finally:
            for key in reversed(held):
                self.send_key_up(key)

    def _marker(self, icon, frame):
        center = icon.find(hunt_view(frame))
        if not center:
            return None, None
        return center, self._distance_label(frame, *center)

    def _distance_label(self, frame, x, y):
        labels = self._map_text(frame, "marker_distance", ((x-32)/960, (y+10)/540, (x+32)/960, (y+32)/540))
        meters = re.search(r"\d+", labels[0].name) if labels else None
        return int(meters[0]) if meters else None

    def _face(self, x):
        offset = x - 480
        if abs(offset) > 12:
            self.active_and_send_mouse_delta(dx=round(max(-600, min(600, 1.65 * offset))), dy=0, steps=5)

    def _escape(self, attempt):
        # 先拉开与墙的距离再抬高；第二次往另一侧绕出凹角。
        self._move(("s",), 0.65)
        self._move(("space", "a" if attempt == 0 else "d"), 1.7 + attempt)
        self._move(("w", "space"), 1.15)

    def _approach(self, site):
        best = math.inf
        last_progress = last_seen = self.active_time()
        escapes = 0
        for frame in self.loop(time_out=180, raise_if_time_out=False):
            center, distance = self._marker(site.icon, frame)
            now = self.active_time()
            if distance is None:
                if now - last_seen > 4:
                    return Approach.LOST
                self.sleep(0.15)
                continue
            last_seen = now
            x, y = center
            self._face(x)
            if distance <= 15:
                return Approach.NEAR
            if distance < best - 2:
                best, last_progress = distance, now
            if now - last_progress >= 6:
                if escapes >= 2:
                    return Approach.BLOCKED
                self.logger.info(f"Kibo flight stalled at {distance}m, escape {escapes + 1}")
                self._escape(escapes)
                escapes += 1
                last_progress = self.active_time()
            elif abs(x - 480) > 100:
                self.sleep(0.18)
            elif y > 315 and distance < 65:
                self._move(("ctrl", "w") if y < 375 else ("ctrl",), 0.65)
            else:
                self._move(("w",), min(1.45, distance / 32))
        return Approach.BLOCKED

    def _clear_pack(self, site):
        if not self._set_mounted(False):
            return Approach.LOST
        self.combat.acquire_target()
        last_near = self.active_time()
        for frame in self.loop(time_out=45, raise_if_time_out=False):
            center, distance = self._marker(site.icon, frame)
            if distance is None:
                if self.active_time() - last_near > 3:
                    return Approach.LOST
                self.sleep(0.15)
                continue
            if distance > 22:
                return Approach.NEAR  # 游戏已指向下一处，重新上坐骑。
            last_near = self.active_time()
            self._face(center[0])
            if distance > 5 and abs(center[0] - 480) < 85:
                self._move(("w",), min(0.75, distance / 12))
            if battle_visible(self.next_frame()):
                started = self.active_time()
                def point_cleared():
                    _, remaining = self._marker(site.icon, self.frame)
                    return (remaining is not None and remaining > 22) or self.active_time() - started > 45
                self.combat.combat_end_condition = point_cleared
                try:
                    self.combat.combat_once(raise_if_not_found=False)
                finally:
                    self.combat.combat_end_condition = None
                # 脱战和自动换点的淡入动画可能暂时遮住米数。
                last_near = self.active_time()
            elif distance <= 13 and self._map_hud(self.next_frame()):
                # 野外中立奇波要先发起普攻才会出现战斗血条。
                self.click(down_time=0.065, after_sleep=0.22)
        return Approach.BLOCKED

    def _hunt(self, item):
        self._habitat = None
        self._tried_nodes = set()
        recover = False
        lost = 0
        while True:
            try:
                site = self._find_site(item)
                self._return_map_hud()
                if site and (recover or site.needs_travel):
                    recover = not self._travel(site)
                    if recover:
                        site = None
                    else:
                        lost = 0
                if site:
                    self.info_set("奇波名", f"{item.name} · {site.district}")
                    while self._set_mounted(True):
                        result = self._approach(site)
                        if result == Approach.NEAR:
                            result = self._clear_pack(site)
                        if result != Approach.NEAR:
                            lost += 1
                            recover = result == Approach.BLOCKED or lost >= 2
                            break
                        self._tried_nodes.clear()
                        lost = 0
                    continue
            except MapUnavailableError as exc:
                self.logger.warning(f"Kibo tracking: {exc}")
            self.log_info(self.tr("暂无可追踪点，稍后重新追踪「{name}」。").format(name=item.name))
            for _ in self.loop(time_out=12, raise_if_time_out=False):
                self.sleep(0.45)

    def run(self):
        key = self.config.get("奇波名", "")
        item = next((t for t in self.registered_kibos() if key in (t.uuid, t.name)), None)
        if item is None:
            raise ValueError(self.tr("请先在奇波管理中注册奇波，再选择追踪目标。"))
        self._special_frame = None
        self._watching = True
        try:
            self._hunt(item)
        except SpecialKiboFound:
            self.log_info(self.tr("发现特殊奇波！已停止操作，请前往捕捉。"), notify=True, images=self._special_frame)
            # 交给用户捕捉时，避免已开启的自动战斗接着出手。
            self.executor.pause()
        finally:
            self._watching = False
            self._special_frame = None
