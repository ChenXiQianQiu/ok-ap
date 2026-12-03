"""Teach and repeat measured movement, including camera-pitched flight and dismounts."""

import math
import time
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import replace
from itertools import accumulate, groupby, pairwise
from threading import Event, Lock, Thread, Timer

import numpy as np
import win32api
import win32con
import win32gui
from ok import TaskDisabledException
from ok.task.exceptions import CaptureBusyException

from src.core.game_window import capture_manual_frame
from src.data.game_map import map_catalog
from src.data.kibo_routes import SITE_RADIUS, RoutePose, RouteSegment
from src.image.kibo_hunt import has_kibo_target_lock, hunt_view
from src.image.route_navigation import MinimapLocator, Scenery, encode_scene, minimap_heading, scene_image


class RouteNavigationError(RuntimeError):
    pass


class RoutePathBlocked(RouteNavigationError):
    """The minimap is readable, but movement cannot advance along the route."""


def _turn(x, z):
    return math.degrees(math.atan2(x, z))


def _angle(value):
    return (value + 180) % 360 - 180


def _pin_yaw_error(here, site, bearing, pin):
    if not pin or math.dist(here, site) < 6:
        return None
    if not 60 < pin[1] < 438 and abs(pin[0]-480) < 210:
        # Above or below the field of view the pin follows the HUD rim. Its X no
        # longer encodes azimuth, particularly when flying directly over the site.
        return None
    pin_bearing = _turn(site[0]-here[0], site[1]-here[1])
    relative = _angle(pin_bearing-bearing)
    if abs(relative) < 31:
        # Even off screen, the pin is clamped to the correct side. Its horizontal
        # displacement is an immediate camera observation, ahead of mount inertia.
        return math.degrees(math.atan((pin[0]-480)/475)) - relative
    if 195 < pin[0] < 765 and 64 < pin[1] < 432:
        yaw = pin_bearing - math.degrees(math.atan((pin[0]-480)/475))
        return _angle(bearing-yaw)
    return None


DIRECTIONS = (("w",), ("w", "d"), ("d",), ("s", "d"), ("s",), ("s", "a"), ("a",), ("w", "a"))


class RouteKeys:
    """Keep common keys down between fixes. Only the executor can start movement."""

    def __init__(self, interaction, can_move):
        self.interaction = interaction
        self.can_move = can_move
        self.held = set()
        self.lock = Lock()
        self.closed = Event()
        self.until = 0
        self.thread = Thread(target=self._watch, name="RouteInput", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def _release(self, keys):
        for key in keys:
            self.interaction.send_key_up(key)
            self.held.remove(key)

    def set(self, *keys):
        with self.lock:
            self.until = time.monotonic() + 0.65
            wanted = set(keys) if self.can_move() else set()
            self._release(self.held - wanted)
            for key in keys:
                if key in wanted and key not in self.held and self.interaction.send_key_down(key, activate=False) is not False:
                    self.held.add(key)

    def _watch(self):
        # A paused task or a blocked capture cannot reach its next frame/finally.
        while not self.closed.wait(0.045):
            with self.lock:
                if self.held and (time.monotonic() >= self.until or not self.can_move()):
                    self._release(self.held.copy())

    def __exit__(self, *_):
        self.closed.set()
        self.thread.join()
        with self.lock:
            self._release(self.held.copy())


class RecordedLine:
    """Follow edges in order, including at crossings and out-and-back turns."""

    def __init__(self, poses):
        self.poses = poses
        self.xy = np.asarray([p.xz for p in poses])
        self.lengths = [0., *accumulate(math.dist(a.xz, b.xz) for a, b in pairwise(poses))]
        self.edge = 0
        self.progress = 0.

    def sample(self, distance):
        edge = min(len(self.poses) - 2, bisect_right(self.lengths, distance) - 1)
        length = self.lengths[edge+1] - self.lengths[edge]
        t = min(1., max(0., (distance - self.lengths[edge]) / length)) if length else 1.
        return edge, t

    def join_after_mount_change(self, position):
        # The T animation keeps moving while its HUD state is being confirmed. Resume
        # on the short stretch actually crossed, up to the next jump or sharp turn.
        self._join_ahead(position, self.lengths[self.edge] + 12, 1.8)

    def _join_ahead(self, position, end, tolerance):
        first = self.edge
        first_axis = self.xy[first+1] - self.xy[first]
        for i in range(first, len(self.xy)-1):
            if self.lengths[i] >= end or self.poses[i].jump:
                break
            a, b = self.xy[i:i+2]
            axis = b - a
            length = self.lengths[i+1] - self.lengths[i]
            if not length:
                continue
            if i > first:
                prior = a - self.xy[i-1]
                if prior @ axis < 0.7 * np.linalg.norm(prior) * length or first_axis @ axis < 0:
                    break
            along = np.clip((position-a) @ axis / length, 0, min(length, end-self.lengths[i]))
            separation = math.dist(position, a + along / length * axis)
            progress = self.lengths[i] + along
            if separation < tolerance and progress >= self.progress:
                self.edge, self.progress, tolerance = i, progress, separation

    def steer(self, position, lookahead):
        while True:
            i = self.edge
            a, b = self.xy[i:i+2]
            axis = b - a
            length = self.lengths[i+1] - self.lengths[i]
            along = (position - a) @ axis / length if length else 0.
            near = math.dist(b, position)
            if i < len(self.poses)-2:
                if near <= 1.15 or (along >= length and near <= 3.2):
                    self.edge = i + 1
                    self.progress = self.lengths[i+1]
                    continue
                if self.poses[i].flying and along >= length and near <= lookahead + 3.2:
                    # Inertia can cross several dense fixes in one bend. Rejoin only
                    # the continuous forward stretch that a flight could have crossed.
                    self._join_ahead(position, self.lengths[i+1] + lookahead, 3.2)
                    if self.edge > i:
                        continue
            self.progress = max(self.progress, self.lengths[i] + np.clip(along, 0, length))
            break
        end = min(self.lengths[-1], self.progress + lookahead)
        for j in range(self.edge+1, len(self.poses)-1):
            if self.lengths[j] >= end:
                break
            incoming = self.xy[j] - self.xy[j-1]
            outgoing = self.xy[j+1] - self.xy[j]
            if incoming @ outgoing < 0.72 * np.linalg.norm(incoming) * np.linalg.norm(outgoing):
                end = self.lengths[j]
                break
        j, t = self.sample(end)
        target = self.xy[j] + t * (self.xy[j+1] - self.xy[j])
        return target


class RouteSteering:
    """Account for mouse turns still in flight between the camera and the player's chevron."""

    def __init__(self, flying):
        self.delay = 0.50 if flying else 0.17
        self.gain = 0.08  # Initial degrees/count. Measured again from the live chevron.
        self.recent = deque()
        self.total = 0
        self.reference = None

    def turn(self, now, dt, heading, bearing):
        while self.recent and now - self.recent[0][0] >= self.delay + 0.09:
            self.recent.popleft()
        pending = sum(dx * min(1., (self.delay + 0.09 - (now-sent)) / 0.18) for sent, dx in self.recent)
        observed_input = self.total - pending
        if self.reference is None or now - self.reference[0] >= 0.55:
            if self.reference:
                _, last_heading, last_input = self.reference
                counts = observed_input - last_input
                if abs(counts) > 45:
                    gain = _angle(heading-last_heading) / counts
                    if 0.015 <= gain <= 0.4:
                        self.gain = 0.8 * self.gain + 0.2 * gain
            self.reference = now, heading, observed_input
        error = _angle(bearing - heading - pending*self.gain)
        if abs(error) <= 2.0:
            return 0
        turn = np.clip(error * (1-math.exp(-3.8*dt)), -155*dt, 155*dt)
        return round(turn / self.gain)

    def sent(self, now, dx):
        self.total += dx
        self.recent.append((now, dx))


class RouteRecorder:
    def __init__(self):
        self.path = []
        self.last_scenery = None

    def observe(self, position, flying, jump, meters, marker, image, *, final=False, lift=0, steering=False, force=False):
        pose = RoutePose(tuple(round(float(v), 2) for v in position), flying, jump, meters, marker=marker, lift=lift)
        previous = self.path[-1] if self.path else None
        scenery = Scenery(image) if image is not None else None
        if previous and previous.flying == flying and not jump and not force:
            travelled = math.dist(previous.xz, pose.xz)
            vertical = False
            if scenery and self.last_scenery:
                if lift or steering:
                    match = self.last_scenery.match(scenery)
                    vertical = bool(match and match.rotation_and_parallax()[1] > 1.5)
                if previous.meters is not None and meters is not None:
                    vertical |= abs(previous.meters - meters) >= 2
            if travelled < (3.0 if flying else 2.0) and not vertical and (not final or travelled < 0.45):
                return
        if scenery:
            pose = replace(pose, scene=encode_scene(image))
        self.path.append(pose)
        self.last_scenery = scenery

    def finish(self):
        """Simplify only ground polylines. Keep bends, jumps, landings and all flight observations."""
        path = self.path
        keep = {0, len(path)-1}
        for i, pose in enumerate(path):
            if pose.flying or pose.scene or pose.jump:
                keep.update((max(0, i-1), i, min(len(path)-1, i+1)))
        anchors = sorted(keep)
        spans = list(pairwise(anchors))
        while spans:
            a, b = spans.pop()
            if b-a < 2:
                continue
            start = np.asarray(path[a].xz)
            delta = np.asarray(path[b].xz) - start
            offsets = np.asarray([p.xz for p in path[a+1:b]]) - start
            along = np.clip(offsets @ delta / max(1e-6, delta @ delta), 0, 1)
            errors = np.linalg.norm(offsets - along[:, None] * delta, axis=1)
            if errors.max() > 0.85:
                pivot = a + 1 + int(errors.argmax())
                keep.add(pivot)
                spans.extend(((a, pivot), (pivot, b)))
        return tuple(path[i] for i in sorted(keep))


def _flight_hovers(poses):
    """Find vertical movement over a stationary minimap fix within one movement mode."""
    if not poses or not poses[0].flying:
        return
    i = 0
    while i + 1 < len(poses):
        j = i
        while j + 1 < len(poses) and math.dist(poses[i].xz, poses[j + 1].xz) <= 0.45:
            j += 1
        if j > i:
            group = poses[i:j + 1]
            ranges = [p.meters for p in group if p.meters is not None]
            vertical = (len(group) >= 3 and any(p.lift for p in group)) or (
                len(ranges) >= 2 and max(ranges) - min(ranges) >= 2)
            first, last = group[0].scene, group[-1].scene
            if not vertical and first and last and first != last:
                # Pitching the camera during take-off also changes the image. Only
                # relative movement of landmarks after removing rotation indicates lift.
                match = Scenery.decode(first).match(Scenery.decode(last))
                vertical = match is not None and match.rotation_and_parallax()[1] > 1.5
            if vertical:
                yield i, j
        i = max(i + 1, j)


def _flight_ranges(segment):
    """Discard inconsistent slant ranges before interpolating short gaps within one flight."""
    path = list(segment.path)
    for i, pose in enumerate(path):
        if pose.flying and pose.meters is not None and pose.meters + 2 < math.dist(pose.xz, segment.site):
            path[i] = replace(pose, meters=None)
    for flying, group in groupby(enumerate(path), key=lambda item: item[1].flying):
        if not flying:
            continue
        fixes = [(i, p) for i, p in group if p.meters is not None]
        for j, (i, p) in enumerate(fixes):
            # OCR sometimes prefixes a digit (46 m -> 746 m). Compare neighbouring
            # observations before interpolating through any bad readings.
            neighbours = [(k, q) for k, q in fixes[max(0, j-3):j+4] if 0 < abs(k-i) <= 6]
            outliers = sum(abs(p.meters-q.meters) > 5 + 2*math.dist(p.xz, q.xz) + 2*abs(i-k)
                           for k, q in neighbours)
            if outliers >= 2 and outliers > len(neighbours)/2:
                path[i] = replace(p, meters=None)
    previous = None
    for i, point in enumerate(path):
        if not point.flying:
            previous = None
            continue
        if point.meters is None:
            continue
        if previous is not None and 1 < i - previous <= 5:
            start = path[previous]
            distances = [math.dist(a.xz, b.xz) for a, b in pairwise(path[previous:i+1])]
            length = sum(distances)
            if length <= 18:
                a = max(0, start.meters**2 - math.dist(start.xz, segment.site)**2)**0.5
                b = max(0, point.meters**2 - math.dist(point.xz, segment.site)**2)**0.5
                for j in range(previous+1, i):
                    t = sum(distances[:j-previous])/length if length > 0.5 else (j-previous)/(i-previous)
                    meters = math.hypot(math.dist(path[j].xz, segment.site), a + t*(b-a))
                    path[j] = replace(path[j], meters=round(meters))
        previous = i
    return path


def _flight_heights(poses, site):
    """Signed height relative to the tracking pin. A climb below the pin reduces slant range."""
    heights = [None if p.meters is None else math.sqrt(max(0., (p.meters + 0.5)**2 - math.dist(p.xz, site)**2))
               for p in poses]
    hints = []
    for i, pose in enumerate(poses):
        if not pose.lift or heights[i] is None:
            continue
        for j in range(i+1, min(i+7, len(poses))):
            if poses[j].lift != pose.lift:
                break
            if heights[j] is not None and abs(heights[j] - heights[i]) > 4:
                side = math.copysign(1, (heights[j] - heights[i]) * pose.lift)
                hints.append((j if heights[j] > heights[i] else i, side))
                break
    signed = {}
    hints.sort()
    hint_indices = [i for i, _ in hints]
    for i, (pose, height) in enumerate(zip(poses, heights, strict=True)):
        if height is not None:
            if hints:
                j = bisect_left(hint_indices, i)
                side = min(hints[max(0, j-1):j+1], key=lambda hint: abs(hint[0]-i))[1]
            else:
                side = -1 if pose.marker and pose.marker[1] < 215 else 1
            signed[id(pose)] = side * height
    return signed


class FlightControl:
    def __init__(self, task, poses, site):
        self.task = task
        self.site = site
        self.heights = _flight_heights(poses, site)
        self.next_read = 0
        self.lift = 0
        self.unconfirmed_range = None
        self.reference_pose = self.reference = None

    def scenery(self, pose, frame):
        if self.reference_pose is not pose:
            self.reference = Scenery.decode(pose.scene)
            self.reference_pose = pose
        return self.reference.match(Scenery(scene_image(frame)))

    def range_error(self, here, meters, a, b, t, *, frame=None):
        horizontal = math.dist(here, self.site)
        ha, hb = self.heights.get(id(a)), self.heights.get(id(b))
        height = ha if t <= 0.5 else hb
        if ha is not None and hb is not None:
            height = (1-t)*ha + t*hb
        if meters is None or meters + 2 < horizontal or height is None:
            self.unconfirmed_range = None
            return None
        error = meters + 0.5 - math.hypot(horizontal, height)
        # A large live discrepancy needs a second reading before it can move the
        # mount. In particular, a single extra OCR digit must never start a climb.
        if abs(error) > 8:
            previous = self.unconfirmed_range
            if previous is None or abs(previous[0]-meters) > 4:
                self.unconfirmed_range = meters, frame
                return None
            if frame is not None and previous[1] is frame:
                return None
            self.unconfirmed_range = meters, None
        else:
            self.unconfirmed_range = None
        return error * (1 if height >= 0 else -1)

    def in_motion(self, frame, center, here, a, b, t, now):
        if now < self.next_read:
            return self.lift, 0
        self.next_read = now + 0.20
        pose = a if t < 0.5 else b
        meters = self.task._distance_label(frame, *center) if center else None
        error = self.range_error(here, meters, a, b, t, frame=frame)
        lift, pitch = pose.lift, 0
        if error is not None:
            if abs(error) > 1.4:
                lift = -1 if error > 0 else 1
            elif error * lift > 0.65:
                lift = 0
        if center and a.marker and b.marker and 58 < center[1] < 438:
            wanted = a.marker[1] + t*(b.marker[1]-a.marker[1])
            if 58 < wanted < 438:
                pitch = center[1] - wanted
        elif error is None and pose.scene and math.dist(here, pose.xz) < 3.0:
            match = self.scenery(pose, frame)
            if match:
                pitch = -2 * match.rotation_and_parallax()[0][1]
        self.lift = lift
        return lift, round(np.clip(0.65*pitch, -70, 70)) if abs(pitch) > 5 else 0


class RouteNavigationMixin:
    def _position_at(self, route, origin, *, after_combat=False):
        locator = MinimapLocator(map_catalog()[route.area_id], origin)
        for frame in self.loop(time_out=4, raise_if_time_out=False):
            position = locator.locate(frame, radius=42)
            if position and math.dist(position, origin) <= SITE_RADIUS:
                return locator
            if after_combat and position and math.dist(position, origin) <= 2 * SITE_RADIUS:
                # A confirmed clear can end with a melee lunge outside the next
                # start radius. Walk back just inside it from a stationary fix.
                here = self._resting_position(locator)
                distance = math.dist(here, origin)
                if distance <= SITE_RADIUS:
                    return locator
                if distance <= 2 * SITE_RADIUS:
                    offset = (SITE_RADIUS - 3) / distance
                    target = tuple(o + (p-o)*offset for p, o in zip(here, origin))
                    with RouteKeys(self.executor.interaction, self._can_drive) as keys:
                        self._follow_line(locator, [RoutePose(here, False), RoutePose(target, False)],
                                          origin, None, keys, stop_at_end=True)
                    if math.dist(self._resting_position(locator), origin) <= SITE_RADIUS:
                        return locator
                break
            self.sleep(0.10)
        raise RouteNavigationError(self.tr("请前往所选路段的起点，并确认小地图地形可见。"))

    def _aim_at_marker(self, icon, goal):
        # Start every demonstration and replay with the same measurable line of sight.
        # This also fixes the heading of a mount whose take-off animation moves it forward.
        for frame in self.loop(time_out=12, raise_if_time_out=False):
            center = icon.find(hunt_view(frame))
            if center:
                dx, dy = np.subtract(center, goal)
                if abs(dx) <= 9 and abs(dy) <= 9:
                    return
                self.active_and_send_mouse_delta(dx=int(np.clip(1.25*dx, -450, 450)),
                                                 dy=int(np.clip(1.15*dy, -240, 240)), steps=4)
            self.sleep(0.10)
        raise RouteNavigationError(self.tr("无法确认追踪标记的地图坐标。"))

    def _record_motion(self, route, index, site, icon, control, report):
        locator = self._position_at(route, route.start(index))
        recorder = RouteRecorder()
        last_fix = self.active_time()
        last_position = locator.position
        # Clear press history from before the recording (menu navigation or a previous run).
        jump_down = bool(win32api.GetAsyncKeyState(win32con.VK_SPACE) & 0x8000)
        falling = False
        fall_stable = None
        previous_fall = previous_range = None
        saving_since = None
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            control.check()
            final = control.save.is_set()
            if final and saving_since is None:
                frame = self._manual_frame()
                saving_since = self.active_time()
            else:
                frame = self._recording_frame()
                if frame is None:
                    control.cancel.wait(0.08)
                    continue
            position = locator.locate(frame)
            riding = self._riding(frame) if position else None
            if position is None or riding is None:
                if final or self.active_time() - last_fix > 4:
                    raise RouteNavigationError(self.tr("无法确认位置或骑乘状态，请重新录制这一段。"))
                continue
            now = self.active_time()
            if now - last_fix > 1.6 and math.dist(last_position, position) > 5:
                raise RouteNavigationError(self.tr("定位中断期间发生了位移，请重新录制这一段。"))
            last_fix, last_position = now, position
            key = win32api.GetAsyncKeyState(win32con.VK_SPACE)
            jump = not riding and not jump_down and bool(key & 0x8001)
            jump_down = bool(key & 0x8000)
            was_flying = bool(recorder.path and recorder.path[-1].flying)
            if was_flying and not riding:
                falling = True
                fall_stable = previous_fall = previous_range = None
            need_scene = riding or falling or not recorder.path
            marker, meters = self._marker(icon, frame) if need_scene else (None, None)
            if meters is not None and meters + 2 < math.dist(position, site):
                meters = None
            image = scene_image(frame) if need_scene else None
            if falling and not riding:
                # Keep the release and landing. Intermediate free-fall heights cannot be held on replay.
                observation = Scenery(image)
                match = previous_fall.match(observation) if previous_fall else None
                if match and match.rotation_and_parallax()[1] < 1 and meters == previous_range:
                    if fall_stable is None:
                        fall_stable = now
                else:
                    fall_stable = None
                previous_fall, previous_range = observation, meters
                landed = fall_stable is not None and now - fall_stable >= 0.45
                if was_flying or landed:
                    # A vertical drop can finish at precisely the same horizontal coordinates.
                    recorder.observe(position, False, jump, meters, marker, image, force=True)
                    falling = not landed
                elif math.dist(recorder.path[-1].xz, position) >= 2:
                    recorder.observe(position, False, jump, None, None, None)
            else:
                falling = False
                lift = int(jump_down) - int(bool(win32api.GetAsyncKeyState(win32con.VK_CONTROL) & 0x8000))
                steering = riding and any(win32api.GetAsyncKeyState(ord(k)) & 0x8000 for k in "WASD")
                recorder.observe(position, riding, jump, meters, marker, image, final=final,
                                 lift=lift if riding else 0, steering=steering)
            if final:
                if falling:
                    # The player may press Save while dropping. The release was recorded
                    # above, but an intermediate altitude cannot be held while on foot.
                    if now - saving_since > 8:
                        raise RouteNavigationError(self.tr("无法确认位置或骑乘状态，请重新录制这一段。"))
                    control.cancel.wait(0.08)
                    continue
                if len(recorder.path) < 2 or math.dist(position, site) > SITE_RADIUS:
                    control.save.clear()
                    saving_since = None
                    report("recording", self.tr("尚未到达指定刷新点，本段录制未保存。"))
                    continue
                return RouteSegment(site, recorder.finish())
            control.cancel.wait(0.045)

    def _recording_frame(self):
        # The editor takes focus when Save is clicked. A foreground capture must never
        # block the worker that handles that very click and restores the game window.
        if self.executor.exit_event.is_set():
            raise TaskDisabledException()
        window = self.hwnd.hwnd
        if not window or win32gui.GetForegroundWindow() != window:
            return None
        try:
            frame = self.executor.method.get_frame(busy_wait=0.06)
        except CaptureBusyException:
            return None
        if frame is None or win32gui.GetForegroundWindow() != window or self.hwnd.hwnd != window:
            return None
        self._inspect_frame(frame)
        return frame

    def _manual_frame(self):
        frame = capture_manual_frame(self.executor.device_manager)
        self._inspect_frame(frame)
        return frame

    def _pulse(self, keys, seconds):
        # Release via the device even if cancellation makes the executor reject ordinary actions.
        self.next_frame()
        interaction = self.executor.interaction
        held = []
        lock = Lock()

        def release():
            with lock:
                while held:
                    interaction.send_key_up(held.pop())

        # Capture or OCR can stall and a paused executor may wait indefinitely. Bound
        # the physical pulse independently, while the task still inspects incoming frames.
        timer = Timer(seconds, release)
        timer.daemon = True
        try:
            for key in keys:
                if interaction.send_key_down(key) is False:
                    raise RouteNavigationError(self.tr("游戏窗口已失去焦点。"))
                held.append(key)
            timer.start()
            for _ in self.loop(time_out=seconds, raise_if_time_out=False):
                self.sleep(min(0.035, seconds))
        finally:
            timer.cancel()
            release()

    def _can_drive(self):
        job = self.executor.current_job
        hwnd = getattr(self.hwnd, "hwnd", None)
        return (bool(hwnd) and not self.executor.exit_event.is_set()
                and not (self._control and self._control.cancel.is_set())
                and not (job and job.cancel_requested)
                and (not self.executor.paused or (job and job.ignore_pause))
                and hwnd == win32gui.GetForegroundWindow())

    def _route_turn(self, dx, dy):
        return self._can_drive() and self.active_and_send_mouse_delta(
            dx=dx, dy=dy, activate=False, steps=3, delay=0.002)

    def _face_departure(self, locator, site, icon, *, line=None, direction=None):
        # A stationary rider's chevron keeps its old heading while the view cone turns.
        rotation = locator.area.projection.rotation_deg
        estimate = None
        for frame in self.loop(time_out=2.4, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                return
            bearing = direction
            if bearing is None:
                target = line.steer(here, 6.)
                if math.dist(here, target) < 1:
                    return
                bearing = _turn(target[0]-here[0], target[1]-here[1])
            camera = minimap_heading(frame, camera=True)
            if camera is not None:
                camera -= rotation
            if camera is not None and (estimate is None or abs(_angle(camera-estimate)) < 25):
                estimate = camera
            elif icon is not None:
                error = _pin_yaw_error(here, site, bearing, icon.find(hunt_view(frame)))
                if error is not None:
                    estimate = bearing-error
            if estimate is None:
                arrow = minimap_heading(frame)
                if arrow is None:
                    return
                estimate = arrow - rotation
            error = _angle(bearing-estimate)
            if abs(error) < 5:
                return
            dx = round(np.clip(error * 8.5, -460, 460))
            if not self._route_turn(dx, 0):
                return
            estimate += 0.08 * dx
            self.sleep(0.09)

    def _coast_to_hover(self, locator, pose, keys):
        """On take-off the mount travels a few metres in its previous facing by itself."""
        best = math.inf
        keys.set()
        started = last_progress = self.active_time()
        for frame in self.loop(time_out=5, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                keys.set()
                continue
            distance = math.dist(here, pose.xz)
            if distance < 1.6:
                return True
            if distance < best - 0.35:
                best, last_progress = distance, self.active_time()
            if self.active_time() - started > 2.2 and self.active_time() - last_progress > 0.75:
                break
        return False

    def _face_takeoff(self, locator, poses, site, icon, keys):
        # T launches along the body's facing, even when the camera is looking at the pin.
        origin = poses[0]
        forward = next((p for p in poses[1:8] if math.dist(p.xz, origin.xz) >= 2.5), None)
        if forward is None:
            return
        desired = _turn(forward.xz[0]-origin.xz[0], forward.xz[1]-origin.xz[1])
        self._face_departure(locator, site, icon, direction=desired)
        try:
            for frame in self.loop(time_out=0.85, raise_if_time_out=False):
                arrow = minimap_heading(frame)
                if arrow is not None and abs(_angle(desired - arrow + locator.area.projection.rotation_deg)) <= 14:
                    break
                keys.set("w")
        finally:
            keys.set()

    def _follow_line(self, locator, poses, site, icon, keys, flight=None, *, after_transition=False,
                     leave_hover=False, stop_at_end=False, dismount_at=None):
        land_at_release = False
        if flight and icon is None and dismount_at is not None and not poses[-1].lift:
            incoming = np.subtract(poses[-1].xz, poses[-2].xz)
            carry = np.subtract(dismount_at, poses[-1].xz)
            length, distance = np.linalg.norm(incoming), np.linalg.norm(carry)
            if length > 0.45 and 0 < distance <= 8 and incoming @ carry >= 0.72 * length * distance:
                # The first on-foot fix measures where T carried a moving rider.
                # If the early release is missed, stop at that measured point. The
                # following on-foot leg verifies the landing, even if the view turned.
                poses = [*poses, RoutePose(dismount_at, True)]
                land_at_release = stop_at_end = True
        line = RecordedLine(poses)
        if leave_hover:
            self._face_departure(locator, site, icon, line=line)
        now = last_motion = last_fix = self.active_time()
        sampled_at = now
        sample_position = locator.position
        speed = 5.
        course = None
        best = -math.inf
        released_lock = False
        last_turn = now - 0.12
        steering = RouteSteering(flight is not None)
        starting = now
        braking = False
        clearance_until = 0.
        tried_clearance = False
        backoff_edge = None
        backoff_until = 0.
        brake_course = None
        brake_probe = brake_until = 0.
        precise = line.lengths[-1] <= 12
        missed_edge = None
        camera_yaw, sector, changed_at = None, 0, now
        jumped = set()
        jump_until = 0.
        for frame in self.loop(time_out=14 + line.lengths[-1]/1.5, raise_if_time_out=False):
            here = locator.locate(frame, radius=33)
            now = self.active_time()
            if here is None:
                if now - last_fix > 0.13:
                    keys.set()
                if now - last_fix > 3:
                    raise RouteNavigationError(self.tr("小地图定位中断超过 3 秒，已停止移动。"))
                continue
            last_fix = now
            if after_transition:
                line.join_after_mount_change(here)
                after_transition = False
            displacement = math.dist(here, sample_position)
            moving_fix = False
            if now - sampled_at >= 0.23:
                elapsed = now - sampled_at
                if displacement > 0.55:
                    course = _turn(here[0]-sample_position[0], here[1]-sample_position[1])
                    moving_fix = True
                speed = 0.5 * speed + 0.5 * min(35., displacement / elapsed)
                sample_position, sampled_at = here, now
            lookahead = min(8.5, max(3.2, speed * (1.0 if flight else 0.78)))
            target = line.steer(here, lookahead)
            remaining = math.dist(poses[-1].xz, here)
            was_braking = braking
            if dismount_at is not None and course is not None and speed > 2:
                # The first on-foot fix was captured AFTER the rider pressed T. Lead the
                # HUD confirmation and the mount's carry using its measured world velocity.
                delta = np.subtract(dismount_at, here)
                ahead = min(8., speed * 0.82)
                forward = np.array([math.sin(math.radians(course)), math.cos(math.radians(course))])
                along_track = delta @ forward
                sideways = abs(delta[0]*forward[1] - delta[1]*forward[0])
                if (line.lengths[-1] - line.progress < ahead and np.linalg.norm(delta) <= ahead
                        and along_track >= -0.5 and sideways <= 1.9):
                    can_dismount = True
                    if icon is not None:
                        _, meters = self._marker(icon, frame)
                        error = flight.range_error(here, meters, poses[-1], poses[-1], 0, frame=frame)
                        can_dismount = error is not None and abs(error) <= 1.6
                    if can_dismount:
                        keys.set()
                        return True
            if not flight:
                for i in (line.edge, line.edge+1):
                    if poses[i].jump and i not in jumped and math.dist(poses[i].xz, here) <= 1.9:
                        jump_until = now + 0.15
                        jumped.add(i)
            a, b = line.xy[line.edge:line.edge+2]
            passed = flight and (here-b) @ (b-a) >= 0 and remaining <= 2.2
            at_end = line.edge == len(poses)-2 and (remaining <= 1.15 or passed)
            if at_end and now >= jump_until:
                if not stop_at_end or speed <= 1.8:
                    return land_at_release
                braking = True
            edge_length = line.lengths[line.edge+1] - line.lengths[line.edge]
            along = (line.progress - line.lengths[line.edge]) / edge_length if edge_length else 1.
            projection = a + along * (b-a)
            cross_track = math.dist(here, projection)
            if cross_track > max(4., 0.65*lookahead):
                # Rejoin this edge before advancing around the next obstacle or bend.
                target = projection + (target-projection) * 0.25
            progress = line.progress - cross_track
            if progress > best + 0.55:
                best, last_motion = progress, now
                released_lock = False
            if now - last_motion > 6:
                keys.set()
                raise RoutePathBlocked(self.tr(
                    "连续 6 秒未能沿路线前进。当前位置（{x:.1f}, {z:.1f}），下一路点（{tx:.1f}, {tz:.1f}）。"
                ).format(x=here[0], z=here[1], tx=b[0], tz=b[1]))
            bearing = _turn(target[0]-here[0], target[1]-here[1])
            if missed_edge is not None and line.edge > missed_edge:
                keys.set()
                self._face_departure(locator, site, icon, line=line)
                missed_edge, camera_yaw, sector = None, None, 0
                sampled_at = last_motion = self.active_time()
                sample_position, course = locator.position, None
                continue
            heading = minimap_heading(frame)
            if heading is not None:
                heading -= locator.area.projection.rotation_deg
                if moving_fix and course is not None and abs(_angle(heading-course)) > 40:
                    # Another map icon can cover part of the arrow near a destination.
                    heading = course
            else:
                heading = course
            starting_turn = now - starting < 0.4
            center = (icon.find(hunt_view(frame))
                      if icon is not None and (flight or heading is None or starting_turn) else None)
            if ((heading is None or starting_turn) and center and abs(center[0]-480) < 160
                    and 65 < center[1] < 430 and math.dist(site, here) > 6):
                heading = _turn(site[0]-here[0], site[1]-here[1]) - math.degrees(math.atan((center[0]-480)/475))
            # A target behind scenery can become visible after leaving the spawn.
            # While locked, forward movement follows it and mouse turns have no effect.
            if (not flight and not released_lock and now - last_motion > 0.7 and heading is not None
                    and abs(_angle(bearing - heading)) > 25 and has_kibo_target_lock(frame)):
                keys.set()
                if self._can_drive() and has_kibo_target_lock(self.next_frame()) and self._can_drive():
                    self.middle_click(name="release target lock", down_time=0.05, after_sleep=0.20)
                    released_lock = True
                    self._face_departure(locator, site, icon, direction=bearing)
                    camera_yaw, sector = None, 0
                    last_motion = self.active_time()
                continue
            dt = min(0.19, max(0., now - last_turn))
            pitch, lift = 0, 0
            if flight:
                j, t = line.sample(line.progress)
                lift, pitch = flight.in_motion(frame, center, here, poses[j], poses[j+1], t, now)
                if (not precise and missed_edge is None and course is not None and cross_track > 3.2
                        and along >= 0.99 and abs(_angle(bearing-course)) > 70):
                    # A sharp bend cannot be skipped. Translate back to the missed
                    # fix instead of banking in circles around it at cruising speed.
                    missed_edge, camera_yaw = line.edge, heading
                if missed_edge is not None:
                    bearing = _turn(b[0]-here[0], b[1]-here[1])
            if braking:
                reversed_course = (course is not None and brake_course is not None
                                   and abs(_angle(course-brake_course)) > 100)
                if (speed <= 1.8 or reversed_course) and not at_end:
                    braking = False
                    precise |= flight is None and stop_at_end
            elif flight and course is not None:
                coast = max(2., speed * 1.15)
                if line.lengths[-1] - line.progress < coast and remaining < coast:
                    # Release forward before a tight final bend and keep the current
                    # camera heading for the last short translation.
                    if not precise:
                        camera_yaw = heading
                        precise = True
                    braking = speed > 3
            if braking and not was_braking:
                brake_course = course
                brake_probe = now + 0.4
                brake_until = now
            translating = precise or missed_edge is not None
            if translating and not braking:
                # A short correction can be behind the player. Keep the camera still and
                # strafe towards it; turning a moving mount through 180° traces a circle.
                if camera_yaw is None:
                    view_yaw = minimap_heading(frame, camera=True)
                    camera_yaw = (view_yaw - locator.area.projection.rotation_deg if view_yaw is not None
                                  else heading if heading is not None else bearing)
                elif moving_fix and now - changed_at > 0.5:
                    camera_yaw += 0.55 * _angle(course - sector*45 - camera_yaw)
                relative = _angle(bearing-camera_yaw)
                if abs(_angle(relative-sector*45)) > 30:
                    sector, changed_at = round(relative/45) % 8, now
            jumping_in_place = not flight and remaining <= 1.15 and now < jump_until
            wanted = [] if braking or jumping_in_place else list(DIRECTIONS[sector])
            if (braking and flight and speed > 2.2 and course is not None and brake_course is not None
                    and abs(_angle(course-brake_course)) < 65):
                # Some mounts keep gliding after W is released. Tap against the
                # measured motion, then let the new key-up take effect before probing again.
                if now >= brake_probe:
                    brake_until = now + 0.18
                    brake_probe = brake_until + 0.4
                if now < brake_until:
                    reverse = sector + 4 if camera_yaw is None else round((course + 180 - camera_yaw) / 45)
                    wanted = list(DIRECTIONS[reverse % 8])
            stalled = now - last_motion
            on_course = heading is not None and abs(_angle(bearing-heading)) <= 50
            if flight and (braking or missed_edge is not None or not on_course or cross_track > 3.2 or stalled > 0.55):
                # A recorded lift belongs to the distance flown. Reusing the same
                # sample while turning back or stuck would hold Space indefinitely.
                lift = pitch = 0
            if flight and icon is None and not braking and on_course and cross_track <= 3.2 and wanted == ["w"]:
                if stalled < 0.55:
                    tried_clearance = False
                    clearance_until = 0.
                elif stalled > 1.2 and speed < 1.8 and not tried_clearance:
                    tried_clearance = True
                    clearance_until = now + 0.7
                if now < clearance_until:
                    lift = 1
                if stalled > 3.5 and tried_clearance and backoff_edge != line.edge:
                    # Holding W can pin the mount under a ledge, including when
                    # rejoining a level recording from the ground below it.
                    # Back away while rising, then climb clear before advancing again.
                    backoff_edge, backoff_until = line.edge, now + 1.55
                    last_motion = now
            if line.edge == backoff_edge and now < backoff_until:
                if now < backoff_until - 1.0:
                    keys.set("s", "space")
                else:
                    keys.set("space")
                continue
            if lift or now < jump_until:
                wanted.append("ctrl" if lift < 0 else "space")
            keys.set(*wanted)
            if not self._can_drive():
                continue
            if dt >= 0.045 or pitch:
                dx = 0
                if heading is not None and not translating and not braking and "w" in wanted:
                    dx = steering.turn(now, dt, heading, bearing)
                if flight and not translating and leave_hover and "w" in wanted and not braking:
                    # After a hover the camera can face a different direction from the
                    # body. Use the pin for a departure aimed at it. On an oblique bend
                    # its perspective is ambiguous and the measured map course governs.
                    if center and abs(_angle(_turn(site[0]-here[0], site[1]-here[1]) - bearing)) < 20:
                        error = _pin_yaw_error(here, site, bearing, center)
                        if error is not None:
                            dx = round(error * 11 * (1-math.exp(-4.2*dt))) if abs(error) > 1.8 else 0
                    dx = round(np.clip(dx, -1200*dt, 1200*dt))
                if dx or pitch:
                    sent = self._route_turn(dx, pitch)
                    if sent and dx:
                        steering.sent(self.active_time(), dx)
                last_turn = now
        keys.set()
        raise RouteNavigationError(self.tr("回放超时，未能到达路点（{x:.1f}, {z:.1f}）。")
                                   .format(x=poses[-1].xz[0], z=poses[-1].xz[1]))

    def _settle_flight(self, locator, pose, icon, keys, flight, *, vertical=False):
        """Only a hover or a mode change needs stationary altitude confirmation."""
        keys.set()
        probe = None
        last_range = None
        range_side = 1
        lift = pose.lift
        verified = 0
        for frame in self.loop(time_out=14, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                keys.set()
                continue
            if math.dist(here, pose.xz) > 3.2:
                keys.set()
                here = self._resting_position(locator)
                separation = math.dist(here, pose.xz)
                if 3.2 < separation <= 8:
                    # A short continuous flight can coast through the same hover
                    # point in both directions. Recheck at rest after each nudge.
                    bearing = _turn(pose.xz[0]-here[0], pose.xz[1]-here[1])
                    self._face_departure(locator, flight.site, icon, direction=bearing)
                    self._pulse(("w",), min(0.30, separation / 20))
                    self._resting_position(locator)
                elif separation > 8:
                    self._follow_line(locator, [replace(pose, xz=here), pose], flight.site, icon, keys, flight,
                                      leave_hover=True, stop_at_end=True)
                    keys.set()
                probe = None
                continue
            center, meters = self._marker(icon, frame) if icon is not None else (None, None)
            error = flight.range_error(here, meters, pose, pose, 0., frame=frame)
            close_range = error is not None and abs(error) <= 1.6
            aim = np.subtract(center, pose.marker) if center and pose.marker else None
            visible = aim is not None and 59 < pose.marker[1] < 438 and 59 < center[1] < 438
            horizontal = math.dist(here, flight.site)
            # On entering hover the camera still faces the direction of travel. For a
            # recorded vertical lift restore its azimuth before comparing elevations.
            if vertical and aim is not None and abs(aim[0]) > 23:
                keys.set()
                self._route_turn(round(np.clip(1.35*aim[0], -275, 275)), 0)
                continue
            if close_range:
                keys.set()
                if vertical and visible and abs(aim[1]) > 10:
                    # Altitude is already measured. Match the remaining elevation
                    # angle with camera pitch while the mount holds its height.
                    self._route_turn(0, round(np.clip(aim[1], -120, 120)))
                    continue
                verified += 1
                if verified >= 2:
                    return
                continue
            verified = 0
            if error is not None:
                lift = -range_side if error > 0 else range_side
                # Slant range has two possible elevations. Keep the corrected
                # direction if several metres of travel reveal the opposite side.
                if last_range and last_range[1] == lift and abs(error) > last_range[0] + 1.5:
                    range_side, lift = -range_side, -lift
                if last_range is None or last_range[1] != lift or abs(error) < last_range[0]:
                    last_range = abs(error), lift
            else:
                match = flight.scenery(pose, frame) if pose.scene else None
                if match:
                    rotation, parallax = match.rotation_and_parallax()
                    if max(abs(rotation)) > 9:
                        keys.set()
                        dx, dy = np.clip(-1.7 * rotation, -180, 180)
                        self._route_turn(round(dx), round(dy))
                        continue
                    if parallax <= 3.2:
                        keys.set()
                        return
                    now = self.active_time()
                    if probe:
                        anchor, since, direction = probe
                        steps = anchor.vertical_steps(match)
                        if steps is not None:
                            if abs(steps) < 0.3:
                                keys.set()
                                return
                            lift = direction if steps > 0 else -direction
                            probe = None
                        elif now - since >= 0.4:
                            # Keep the same landmarks as the probe's baseline. If
                            # they cannot measure its effect, hold altitude.
                            keys.set()
                            continue
                    if probe is None:
                        lift = lift or 1
                        probe = match, now, lift
                elif visible and abs(aim[1]) <= 8 and abs(aim[0]) < 22:
                    keys.set()
                    return
                elif aim is not None and abs(aim[0]) > 25 and horizontal > 3:
                    keys.set()
                    self._route_turn(round(np.clip(aim[0], -240, 240)), 0)
                    continue
                else:
                    keys.set()
                    continue
            keys.set("space" if lift > 0 else "ctrl")
        keys.set()
        raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))

    def _landed(self, locator, pose, icon):
        last_scene = last_meters = stable_since = None
        for frame in self.loop(time_out=9, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                continue
            meters = self._marker(icon, frame)[1] if icon is not None else None
            if meters is not None and pose.meters is not None and abs(meters - pose.meters) <= 2:
                return
            scene = Scenery(scene_image(frame))
            match = last_scene.match(scene) if last_scene else None
            if match and match.rotation_and_parallax()[1] < 1 and meters == last_meters:
                if stable_since is None:
                    stable_since = self.active_time()
                elif self.active_time() - stable_since > 0.45:
                    return
            else:
                stable_since = None
            last_scene, last_meters = scene, meters
        raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))

    def _resting_position(self, locator):
        anchor = None
        since = self.active_time()
        for frame in self.loop(time_out=4, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                anchor = None
            elif anchor is None or math.dist(anchor, here) > 0.35:
                anchor, since = here, self.active_time()
            elif self.active_time() - since >= 0.24:
                return here
        raise RouteNavigationError(self.tr("未能从小地图确认角色已停稳，已停止回放。"))

    def replay_segment(self, route, index, segment, icon=None, *, locator=None, take_off=None):
        if locator is None:
            locator = self._position_at(route, route.start(index))
        path = _flight_ranges(segment)
        first = path[0]
        if not self._set_mounted(first.flying):
            raise RouteNavigationError(self.tr("未能确认骑乘状态。"))
        if icon is not None and first.marker and abs(first.marker[0]-480) < 35 and abs(first.marker[1]-270) < 35:
            self._aim_at_marker(icon, first.marker)
        start = 0
        with RouteKeys(self.executor.interaction, self._can_drive) as keys:
            while start < len(path):
                mode = path[start].flying
                end = start + 1
                while end < len(path) and path[end].flying == mode:
                    end += 1
                if start:
                    keys.set()
                    if mode:
                        self._face_takeoff(locator, path[start:end], segment.site, icon, keys)
                    if mode and take_off is not None:
                        confirmed = take_off()
                        take_off = None
                    else:
                        confirmed = self._set_mounted(mode)
                    if not confirmed:
                        raise RouteNavigationError(self.tr("未能确认骑乘状态。"))
                poses = list(path[start:end])
                flight = FlightControl(self, poses, segment.site) if mode else None
                # Starting within the site's radius may still put us several metres off
                # the recorded path. Join its actual first coordinate from the current fix.
                if len(poses) == 1 or (start == 0 and math.dist(locator.position, poses[0].xz) > 1.15):
                    poses.insert(0, replace(poses[0], xz=locator.position, jump=False))
                if start == 0 and flight:
                    if poses[0] is not first:
                        self._follow_line(locator, poses[:2], segment.site, icon, keys, flight)
                        poses.pop(0)
                    self._settle_flight(locator, first, icon, keys, flight)
                    keys.set()
                begin = 0
                for i, j in _flight_hovers(poses):
                    coasting = (start and begin == 0 and math.dist(poses[0].xz, poses[i].xz) < 12
                                and self._coast_to_hover(locator, poses[i], keys))
                    if begin < i and not coasting:
                        self._follow_line(locator, poses[begin:i+1], segment.site, icon, keys, flight,
                                          after_transition=bool(start and begin == 0), leave_hover=True,
                                          stop_at_end=True)
                    # Follow the intermediate views on an untracked vertical climb.
                    # The final view may have no landmarks in common with take-off.
                    checkpoints = poses[i+1:j+1] if icon is None else [poses[j]]
                    for pose in checkpoints:
                        self._settle_flight(locator, pose, icon, keys, flight, vertical=True)
                    keys.set()
                    begin = j
                ready_to_dismount = False
                if begin < len(poses)-1:
                    release = path[end].xz if flight and end < len(path) else None
                    ready_to_dismount = self._follow_line(
                        locator, poses[begin:], segment.site, icon, keys, flight,
                        after_transition=bool(start and begin == 0), leave_hover=begin > 0,
                        stop_at_end=bool(flight and release is None), dismount_at=release)
                keys.set()
                if flight and begin < len(poses)-1 and not ready_to_dismount:
                    self._settle_flight(locator, poses[-1], icon, keys, flight)
                    keys.set()
                if start and not mode and poses[-1].scene:
                    self._landed(locator, poses[-1], icon)
                start = end
            last = path[-1]
            # Recording can stop anywhere inside the spawn radius. A standalone preview
            # finishes at the coordinate shown in the editor, including this last approach.
            destination = RoutePose(segment.site, last.flying) if icon is None else last
            for attempt in range(2):
                here = self._resting_position(locator)
                if math.dist(here, destination.xz) <= 2.0 and math.dist(here, segment.site) <= SITE_RADIUS:
                    return
                if attempt == 0:
                    correction = [replace(destination, xz=here, jump=False), replace(destination, jump=False)]
                    self._follow_line(locator, correction, segment.site, icon, keys, flight, stop_at_end=bool(flight))
                    keys.set()
                    if flight and destination.scene:
                        self._settle_flight(locator, destination, icon, keys, flight)
                        keys.set()
        raise RouteNavigationError(self.tr(
            "停稳后的坐标（{x:.1f}, {z:.1f}）超出目标（{tx:.1f}, {tz:.1f}）的到达范围。"
        ).format(x=here[0], z=here[1], tx=destination.xz[0], tz=destination.xz[1]))
