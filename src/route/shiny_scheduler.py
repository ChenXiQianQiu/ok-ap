"""Shiny hunting actions and continuous marker checks for recorded routes."""

from src.combat import Combat, CombatTeamError
from src.core.base_mixin.map_mixin import MapLockedError, WaypointLockedError
from src.image.combat_hud import battle_visible
from src.image.kibo_hunt import has_kibo_target_lock, hunt_view, shiny_badge_rim, special_kibo_markers
from src.image.route_navigation import minimap_heading
from src.image.team_portraits import read_team_hud
from src.route.base_scheduler import RoutePause
from src.route.default_scheduler import DefaultScheduler, PointResult
from src.route.navigation import RouteNavigationError, party_and_minimap_visible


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


class ShinyScheduler(DefaultScheduler):
    inspection_interval = 0.18

    def __init__(self, task, route):
        super().__init__(task, route)
        self.combat = ShinyRouteCombat(task)

    def has_target_lock(self, frame):
        return has_kibo_target_lock(frame)

    def on_point(self, index, lap):
        return PointResult.REJOIN if self._clear_site() else PointResult.NEXT

    def should_repeat(self, lap):
        return True

    def _retry_lap(self, exc, moving_segment, retried):
        if isinstance(exc, (MapLockedError, WaypointLockedError, CombatTeamError)) or not self.task._can_drive():
            return False
        self.combat.reset_combat_state("restarting shiny route")
        # A failed capture can also break task.sleep(), which inspects frames.
        self.task.executor.sleep(0.2)
        if not self.task._can_drive():
            return False
        location = f" on segment {moving_segment + 1}" if moving_segment is not None else ""
        self.task.logger.warning(f"Restarting shiny route from the first segment after {type(exc).__name__}{location}: {exc}")
        return True

    def before_input(self):
        if self.combat.state.active:
            self.task.next_frame()

    def on_frame(self, frame):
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
            if (shiny_badge_rim(view, x, y) or (x < 119 and y < 111 and self.task._map_hud(frame))
                    or self.task._map_text(frame, "marker_distance", label)):
                raise RoutePause(self.task.tr("发现闪光奇波！已停止操作，请前往捕捉。"), frame)

    def _search_view(self, frame):
        if not (has_kibo_target_lock(frame) or battle_visible(frame)):
            # The white character menu icon can blend into a bright sky mid-turn.
            # The minimap, party slots and explicit Mount prompt also establish the on-foot HUD.
            if (not self.task._map_hud(frame)
                    and not (party_and_minimap_visible(frame) and self.task._riding(frame) is False)):
                raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))
            frame = self.combat.acquire_target()
            if not (has_kibo_target_lock(frame) or battle_visible(frame)):
                return False
        engaged = False
        for sidestep in ("a", "d", None):
            entered = self.combat.combat_once(raise_if_not_found=False)
            engaged = engaged or bool(entered)
            if not entered or self.combat.last_result.reason != ShinyRouteCombat.REPOSITION_REASON:
                return engaged
            if not has_kibo_target_lock(self.task.next_frame()):
                return engaged
            if sidestep is None:
                raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))
            # Melee attacks can keep lunging into the same rock below a flying Kibo.
            # Step clear of its face, then jump towards the still-locked target.
            self.task._pulse(("s", sidestep), 1.1)
            self.task._pulse(("w", "space"), 0.7)

    def _wait_for_field_after_combat(self):
        # An ultimate can start as the last enemy falls and hide the entire HUD.
        # Keep inspecting frames without turning or reacquiring during the cutscene.
        for frame in self.task.loop(time_out=6, raise_if_time_out=False):
            if self.task._map_hud(frame) or party_and_minimap_visible(frame):
                return frame
        raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))

    def _clear_site(self):
        if not self.task._set_mounted(False):
            raise RouteNavigationError(self.task.tr("未能确认骑乘状态。"))
        frame = self.task.next_frame()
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
            if dx and not self.task._route_turn(dx, 0):
                raise RouteNavigationError(self.task.tr("游戏窗口已失去焦点。"))
            self.task.sleep(0.08)
            frame = self._wait_for_field_after_combat() if engaged else self.task.next_frame()
            observed = minimap_heading(frame, camera=True)
            if heading is not None and observed is not None and abs(dx) >= 200:
                measured = ((observed - heading + 180) % 360 - 180) / dx
                if 0.03 <= measured <= 0.2:
                    gain = measured
            heading = observed
        return engaged
