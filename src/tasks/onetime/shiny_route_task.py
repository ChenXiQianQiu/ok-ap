"""A fixed-origin shiny hunt and the executor-side operations used by its route editor."""

import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event

from ok import TaskDisabledException, og
from ok.device.capture_methods.bitblt import ForegroundBitBltCaptureMethod

from src.combat import META, Combat
from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.map_mixin import MapLocalizationError, MapUnavailableError
from src.data.game_map import map_catalog
from src.data.kibo_routes import SITE_RADIUS, RoutePose, route_store
from src.image.combat_hud import battle_visible
from src.image.kibo_hunt import has_kibo_target_lock, hunt_view, shiny_badge_rim, special_kibo_markers
from src.image.route_navigation import MinimapLocator, minimap_heading
from src.image.team_portraits import read_team_hud
from src.tasks.kibo_routes.navigation import RouteKeys, RouteNavigationError, RouteNavigationMixin, RoutePathBlocked


class SpecialKiboFound(TaskDisabledException):
    """Release held inputs before notifying the player."""


def _party_and_minimap_visible(frame):
    return any(read_team_hud(frame)) and minimap_heading(frame) is not None


@dataclass
class RecordingControl:
    save: Event = field(default_factory=Event)
    cancel: Event = field(default_factory=Event)

    def check(self):
        if self.cancel.is_set():
            raise TaskDisabledException()


class ShinyRouteCombat(Combat):
    REPOSITION_REASON = "route target remained locked for 45 seconds"

    def detect_in_combat(self):
        # A neutral Kibo's lock star is visible before any attack reveals its HP.
        if has_kibo_target_lock(self.task.frame):
            self._last_battle_hud = self.task.active_time()
            return True
        return super().detect_in_combat()

    def on_combat_check(self):
        if self.task.active_time() - self.state.started_at >= 45 and has_kibo_target_lock(self.task.frame):
            self.raise_not_in_combat(self.REPOSITION_REASON)
        return super().on_combat_check()


class ShinyRouteTask(RouteNavigationMixin, BaseGameTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.combat = ShinyRouteCombat(self, META)
        self._watching = False
        self.name = self.tr("自动刷闪")
        self.description = self.tr("从固定传送点循环执行已录制的刷闪路线。")
        self.default_config = {"刷闪路线": ""}
        self.config_type = {"刷闪路线": {"type": "drop_down", "options": [], "options_provider": self.route_choices,
                                      "placeholder": "选择路线"}}
        self._control = None
        self._next_inspection = 0.0

    def route_choices(self):
        choices = {}
        for key in route_store.folders():
            try:
                route = route_store.load(key)
                if route.sites:
                    choices[key] = route.name
            except (OSError, ValueError, KeyError) as exc:
                self.logger.warning(f"Cannot load route {key}: {exc}")
        return choices

    def click(self, *args, **kwargs):
        if self._watching and self.combat.state.active:
            self.next_frame()
        return super().click(*args, **kwargs)

    def send_key(self, *args, **kwargs):
        if self._watching and self.combat.state.active:
            self.next_frame()
        return super().send_key(*args, **kwargs)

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

    def active_time(self):
        # An editor job can run while the ordinary task scheduler is paused.
        job = getattr(self.executor, "current_job", None)
        if job is not None and job.ignore_pause and self.executor.is_executor_thread():
            return time.monotonic()
        return super().active_time()

    def _inspect_frame(self, frame):
        if self._control:
            self._control.check()
        if frame is None:
            raise RouteNavigationError(self.tr("未能获取游戏画面，请重试。"))
        if self._watching:
            view = hunt_view(frame)
            for x, y in special_kibo_markers(view):
                # The numbered party badges can acquire the marker's blue and gold
                # outline when a companion passes behind the translucent slots.
                if 917 <= x <= 944 and any(
                    contrast and abs(y - (116.75 + 42.5 * slot)) <= 12
                    for slot, contrast in enumerate(read_team_hud(frame))
                ):
                    continue
                label = (max(0, x-37)/960, (y+10)/540, min(960, x+30)/960, min(540, y+48)/540)
                if (shiny_badge_rim(view, x, y) or (x < 119 and y < 111 and self._map_hud(frame))
                        or self._map_text(frame, "marker_distance", label)):
                    self._special_frame = frame
                    raise SpecialKiboFound()

    def next_frame(self):
        if self._control:
            self._control.check()
        frame = super().next_frame()
        self._inspect_frame(frame)
        self._next_inspection = time.monotonic() + 0.18
        return frame

    def sleep(self, seconds):
        if not self._watching:
            return super().sleep(seconds)
        for _ in self.loop(time_out=seconds, yield_frame=False, raise_if_time_out=False):
            if self._control:
                self._control.check()
            if time.monotonic() >= self._next_inspection:
                self.next_frame()
            super().sleep(min(seconds, 0.06))
        return True

    @contextmanager
    def watching(self, control=None):
        # Foreground BitBlt captures the desktop, including our own OCR annotations.
        # A stale map-title box can otherwise be read as a second map and send Esc on the HUD.
        overlay = getattr(og.app, "overlay_window", None)
        hide_boxes = (overlay is not None and isinstance(self.executor.method, ForegroundBitBltCaptureMethod)
                      and og.app.ok_config.get("use_overlay", False))
        self._special_frame = None
        self._control = control
        self._watching = True
        try:
            if hide_boxes:
                overlay.set_boxes_enabled(False)
            yield
        except SpecialKiboFound:
            self.executor.pause()
            self.log_info(self.tr("发现闪光奇波！已停止操作，请前往捕捉。"), notify=True, images=self._special_frame)
            raise
        finally:
            self._watching = False
            self._control = None
            self._special_frame = None
            if hide_boxes and getattr(og.app, "overlay_window", None) is overlay:
                overlay.set_boxes_enabled(og.app.ok_config.get("use_overlay", False))

    def create_route(self, name, store=route_store):
        frame = self._manual_frame()
        # The atlas also lists fast-travel destinations at bosses and other landmarks.
        # Use the arrival position of every local teleport, independent of its map icon.
        nodes = [(area, point) for area in map_catalog().values() for point in area.waypoints
                 if point.spawn_xz is not None and point.target_scene_id == area.scene_id]
        # The player is standing at a known teleport. Verify the local terrain on two
        # fresh frames before falling back to the regional map.
        candidates = []
        for area, point in nodes:
            if self._control:
                self._control.check()
            locator = MinimapLocator(area, point.spawn_xz)
            here = locator.locate(frame, radius=32)
            if here and math.dist(here, point.spawn_xz) <= SITE_RADIUS:
                candidates.append((locator, point))
        if candidates:
            confirmation = self._manual_frame()
            matches = [(locator.area, point, here) for locator, point in candidates
                       if (here := locator.locate(confirmation)) and math.dist(here, point.spawn_xz) <= SITE_RADIUS]
            if len(matches) == 1:
                return store.create(name, *matches[0])

        try:
            position = self.get_player_position()
        except MapUnavailableError as exc:
            raise RouteNavigationError(self.tr("无法读取当前位置。请返回游戏主界面，站到起始传送点旁后重试。")) from exc
        nearby = [(area, point) for area, point in nodes if area.id == position.area_id
                  and math.dist((position.x, position.z), point.spawn_xz) <= SITE_RADIUS]
        if len(nearby) != 1:
            raise RouteNavigationError(self.tr("请站到一个已解锁的传送点旁，再新建路线。"))
        return store.create(name, *nearby[0], (position.x, position.z))

    def edit_segment(self, route, index, control, report, store=route_store):
        path = self._record_motion(route, index, control, report)
        control.check()
        return store.save_segment(route, index, path)

    def preview_segment(self, route, index):
        self._manual_frame()
        self.replay_segment(route, index, route.segment(index))

    def _search_view(self, frame):
        if not (has_kibo_target_lock(frame) or battle_visible(frame)):
            # The white character menu icon can blend into a bright sky mid-turn.
            # The minimap, party slots and explicit Mount prompt also establish the on-foot HUD.
            if (not self._map_hud(frame)
                    and not (_party_and_minimap_visible(frame) and self._riding(frame) is False)):
                raise RouteNavigationError(self.tr("无法确认本刷新点已清空，已停止刷闪。"))
            frame = self.combat.acquire_target()
            if not (has_kibo_target_lock(frame) or battle_visible(frame)):
                return False
        engaged = False
        for sidestep in ("a", "d", None):
            entered = self.combat.combat_once(raise_if_not_found=False)
            engaged = engaged or bool(entered)
            if not entered or self.combat.last_result.reason != ShinyRouteCombat.REPOSITION_REASON:
                return engaged
            if not has_kibo_target_lock(self.next_frame()):
                return engaged
            if sidestep is None:
                raise RouteNavigationError(self.tr("无法确认本刷新点已清空，已停止刷闪。"))
            # Melee attacks can keep lunging into the same rock below a flying Kibo.
            # Step clear of its face, then jump towards the still-locked target.
            self._pulse(("s", sidestep), 1.1)
            self._pulse(("w", "space"), 0.7)

    def _wait_for_field_after_combat(self):
        # An ultimate can start as the last enemy falls and hide the entire HUD.
        # Keep inspecting frames without turning or reacquiring during the cutscene.
        for frame in self.loop(time_out=6, raise_if_time_out=False):
            if self._map_hud(frame) or _party_and_minimap_visible(frame):
                return frame
        raise RouteNavigationError(self.tr("无法确认本刷新点已清空，已停止刷闪。"))

    def _clear_site(self):
        if not self._set_mounted(False):
            raise RouteNavigationError(self.tr("未能确认骑乘状态。"))
        frame = self.next_frame()
        first_heading = heading = minimap_heading(frame, camera=True)
        # Live camera yaw is about 90 degrees per 1170 mouse counts at default sensitivity.
        gain = 90 / 1170
        engaged = False
        for side in range(4):
            fought = self._search_view(frame)
            engaged |= fought
            if fought:
                frame = self._wait_for_field_after_combat()
            if side == 3:
                break
            if fought:
                heading = minimap_heading(frame, camera=True)
            turn = 90
            if first_heading is not None and heading is not None:
                error = (first_heading + (side + 1) * 90 - heading + 180) % 360 - 180
                # A stationary terrain edge can be mistaken for the camera cone.
                if fought or 35 <= error <= 145:
                    turn = error
            dx = round(turn / gain)
            if dx and not self._route_turn(dx, 0):
                raise RouteNavigationError(self.tr("游戏窗口已失去焦点。"))
            self.sleep(0.08)
            frame = self._wait_for_field_after_combat() if engaged else self.next_frame()
            observed = minimap_heading(frame, camera=True)
            if heading is not None and observed is not None and abs(dx) >= 200:
                measured = ((observed - heading + 180) % 360 - 180) / dx
                if 0.03 <= measured <= 0.2:
                    gain = measured
            heading = observed
        return engaged

    def _replay_after_combat(self, route, index, path):
        # A melee chase can finish tens of metres from the spawn, even below its ledge.
        locator = MinimapLocator(map_catalog()[route.area_id], route.start(index))
        for frame in self.loop(time_out=3, raise_if_time_out=False):
            here = locator.locate(frame, radius=100)
            if here is not None:
                break
        else:
            raise RouteNavigationError(self.tr("请前往所选路段的起点，并确认小地图地形可见。"))
        take_off = None
        if not path[0].flying and math.dist(here, path[0].xz) > 2:
            airborne = next((i for i, pose in enumerate(path) if pose.flying), None)
            # Short takeoff runs can span two ground fixes. Walking back to their
            # first fix after chasing a Kibo below a ledge can lead into the cliff.
            if airborne and all(not p.jump and math.dist(p.xz, path[airborne].xz) <= 4 for p in path[:airborne]):
                approach = (RoutePose(here, False), RoutePose(here, True))
                take_off = (self._take_off_beyond_site if math.dist(here, path[airborne].xz) > SITE_RADIUS
                            else self._take_off_near_site)
                path = (*approach, *path[airborne:])
            else:
                self._join_ground_path(locator, path[0].xz)
        self.replay_segment(route, index, path, locator=locator, take_off=take_off)

    def _join_ground_path(self, locator, target):
        # A tree can obstruct the straight approach from where a melee chase ended.
        for sideways in (0, 6, -6):
            here = locator.position
            dx, dz = target[0] - here[0], target[1] - here[1]
            distance = math.hypot(dx, dz)
            if distance <= 2:
                return
            points = [here, target]
            if sideways:
                ox, oz = sideways * dz / distance, -sideways * dx / distance
                points[1:1] = [(here[0] + ox, here[1] + oz), (target[0] + ox, target[1] + oz)]
            bearing = math.degrees(math.atan2(points[1][0] - here[0], points[1][1] - here[1]))
            self._face_departure(locator, direction=bearing)
            try:
                with RouteKeys(self.executor.interaction, self._can_drive) as keys:
                    self._follow_line(locator, [RoutePose(p, False) for p in points], keys)
                return
            except RouteNavigationError:
                if sideways == -6 or not self._can_drive() or locator.locate(self.next_frame()) is None:
                    raise

    def _take_off_near_site(self):
        # A large mount needs more clearance than the on-foot character beside a cliff.
        for step in (None, "d", "w", "a"):
            frame = self.next_frame()
            riding = self._riding(frame)
            if riding is True:
                return True
            if not self._map_hud(frame) and not (riding is False and _party_and_minimap_visible(frame)):
                return False
            if step:
                self._pulse((step,), 0.70)
            self.send_key("t", down_time=0.09, after_sleep=0.55)
            for frame in self.loop(time_out=0.8, raise_if_time_out=False):
                if self._riding(frame) is True:
                    return True
        return False

    def _take_off_beyond_site(self):
        if not self._take_off_near_site():
            return False
        # A chase below the recorded launch can leave the rider facing a rock wall.
        # Back out from under its lip and gain height before steering back to the route.
        self._pulse(("s", "space"), 0.8)
        self._pulse(("space",), 4.5)
        return True

    def run_route(self, route):
        segments = [route.segment(i) for i in range(len(route.sites))]
        if not segments:
            raise RouteNavigationError(self.tr("请先录制一条刷闪路线。"))
        retried_segments = set()
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            try:
                self.teleport_to(route.area_id, route.waypoint_id)
            except MapLocalizationError as exc:
                # Stacked icons can hide the atlas arrow after a successful teleport.
                # The first segment independently verifies the origin on the live minimap.
                self.logger.info(f"Verifying route teleport on the minimap: {exc}")
                self._return_map_hud()
            engaged = False
            for index, segment in enumerate(segments):
                self.info_set(self.tr("刷新点"), f"{index+1}/{len(segments)}")
                try:
                    if engaged:
                        self._replay_after_combat(route, index, segment)
                    else:
                        self.replay_segment(route, index, segment)
                except RoutePathBlocked as exc:
                    if index in retried_segments or not self._can_drive():
                        raise
                    # Teleporting also releases a character wedged in scenery after
                    # combat. A second obstacle on a different leg can recover too.
                    self.logger.warning(
                        f"Restarting route at its waypoint after blocked movement on segment {index + 1}: {exc}")
                    retried_segments.add(index)
                    break
                engaged = self._clear_site()
            else:
                retried_segments.clear()

    def run(self):
        key = self.config.get("刷闪路线")
        if not key:
            raise RouteNavigationError(self.tr("请先在刷闪路径管理中录制并选择路线。"))
        try:
            with self.watching():
                self.run_route(route_store.load(key))
        except SpecialKiboFound:
            return
