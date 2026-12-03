import math
import shutil
import unittest
from collections import deque
from concurrent.futures import Future
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

import cv2
import numpy as np
from ok import TaskDisabledException
from ok.device.capture_methods.bitblt import ForegroundBitBltCaptureMethod
from ok.ui.qt.kit.dialogs import Dialog
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from src.core.base_mixin.map_mixin import KiboNotInDistrict, MapLocalizationError, MapMixin, NoTrackableKibo
from src.data.game_map import map_catalog
from src.data.kibo_routes import KiboRouteStore, RoutePose, RouteSegment
from src.data.kibo_templates import KiboTemplate
from src.data.lang import LangAccessor
from src.gui.kibo_route_tab import KiboRouteTab, _NewRouteDialog
from src.image.kibo_hunt import (
    TrackedKiboIcon,
    has_kibo_target_lock,
    hunt_view,
    shiny_badge_rim,
    special_kibo_alert,
    special_kibo_markers,
)
from src.image.route_navigation import (
    MinimapLocator,
    SceneMatch,
    _rotation_fields,
    encode_scene,
    minimap_heading,
    scene_image,
)
from src.tasks.kibo_routes.navigation import (
    FlightControl,
    RecordedLine,
    RouteKeys,
    RouteNavigationError,
    RoutePathBlocked,
    RouteRecorder,
    RouteSteering,
    _flight_hovers,
    _flight_ranges,
    _pin_yaw_error,
)
from src.tasks.onetime.shiny_route_task import RecordingControl, ShinyRouteCombat, ShinyRouteTask, SpecialKiboFound

FIXTURES = Path(__file__).parent / "fixtures"


class TestRouteTransfer(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = KiboRouteStore(self.root / "source" / "kibo_route")
        self.area = map_catalog()[100000]
        self.waypoint = self.area.waypoint(1000003)
        self.item = KiboTemplate(str(uuid4()), "浮蝶", np.random.default_rng(4).integers(
            0, 256, size=(112, 104, 3), dtype=np.uint8))
        self.route = self.store.create("北线", self.area, self.waypoint, self.item)
        self.start = self.route.start(0)
        self.site = (self.start[0]+23, self.start[1])
        self.segment = RouteSegment(self.site, (RoutePose(self.start, False), RoutePose(self.site, False)))

    def test_copied_folder_tracks_its_own_portrait_and_preserves_coordinates(self):
        self.store.save_segment(self.route, 0, self.segment)
        fresh = KiboRouteStore(self.root / "fresh" / "kibo_route")
        shutil.copytree(self.route.directory, fresh.directory / "renamed-on-copy")
        shutil.rmtree(self.store.directory)
        route = fresh.load(fresh.folders()[0])
        self.assertEqual(route.waypoint_id, self.waypoint.id)
        self.assertEqual(route.segment(0), self.segment)
        self.assertEqual(route.kibo.uuid, self.item.uuid)
        np.testing.assert_array_equal(route.kibo.image, self.item.image)
        task = Mock()
        task.loop = lambda **_: [object()]
        task._select_exploration_kibo.return_value = route.kibo
        task._map_text.side_effect = lambda frame, key, region: [object()] if key in (
            "kibo_tracking_prompt", "stop_tracking") else []
        task.ocr.return_value = [object()]
        self.assertIs(MapMixin.track_kibo(task, route.kibo), route.kibo)
        task.registered_kibos.assert_not_called()

    def test_failed_rerecord_keeps_previous_and_following_segments(self):
        route = self.store.save_segment(self.route, 0, self.segment)
        second = self.site[0], self.site[1]+22
        next_segment = RouteSegment(second, (RoutePose(self.site, False), RoutePose(second, False)))
        route = self.store.save_segment(route, 1, next_segment)
        for target in (second, (900, 800)):
            with self.assertRaises(ValueError):
                self.store.save_segment(route, 0, RouteSegment(target, self.segment.path))
        self.assertEqual(route.segment(0), self.segment)
        midway = RoutePose((self.start[0]+10, self.start[1]+2), False)
        updated = RouteSegment(self.site, (self.segment.path[0], midway, self.segment.path[1]))
        new = self.store.save_segment(route, 0, updated)
        self.assertEqual(new.segment(0), updated)
        self.assertEqual(new.segment(1), next_segment)
        with self.assertRaises(OSError), patch("src.data.kibo_routes.os.replace", side_effect=OSError):
            self.store.save_segment(route, 0, self.segment)
        self.assertEqual(new.segment(0), updated)

    def test_manager_lists_transferred_segments_and_recording_controls(self):
        self.store.save_segment(self.route, 0, self.segment)
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        tab = KiboRouteTab(self.store)
        tab.show()
        app.processEvents()
        self.assertEqual(tab.segments.count(), 1)
        self.assertTrue(tab.preview.isEnabled())
        self.assertTrue(tab.delete.isEnabled())
        task = Mock()
        with patch.object(tab, "_launch", side_effect=lambda action, _: action(task, RecordingControl())):
            tab.preview.click()
        task.preview_segment.assert_called_once_with(tab.route, 0)
        tab.control = RecordingControl()
        tab._progress("ready", "")
        tab.start.click()
        self.assertTrue(tab.control.start.is_set())
        tab._progress("recording", "")
        self.assertFalse(tab.preview.isEnabled())
        tab.save.click()
        self.assertTrue(tab.control.save.is_set())
        tab.close()

    def test_new_route_dialog_selects_registered_kibo_and_actual_node(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        other = KiboTemplate(str(uuid4()), "浮蝶", self.item.image)
        tab = KiboRouteTab(self.store, SimpleNamespace(templates=lambda: (other, self.item)))
        tab.show()
        app.processEvents()
        task = Mock()
        task.watching = ShinyRouteTask.watching.__get__(task)
        task.create_route = ShinyRouteTask.create_route.__get__(task)
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[35:211, 56:233] = cv2.imread(str(FIXTURES / "map/nightfall_spawn_minimap.png"))
        task._manual_frame.side_effect = [frame, frame.copy()]
        def submit(work, **_):
            job = SimpleNamespace(future=Future())
            job.future.set_result(work())
            return job
        tab.executor = SimpleNamespace(device_manager=SimpleNamespace(capture_method=object()),
                                      current_task=None, current_job=None, exclusive_owner=None, submit=submit)
        states = []

        def fill_dialog():
            dialog = tab.findChild(_NewRouteDialog)
            dialog.target.setCurrentIndex(1)
            dialog.name_edit.setText("  ")
            states.append((dialog.target.currentText(), dialog.ok_button.isEnabled()))
            dialog.name_edit.setText(" 南线 ")
            dialog.ok_button.click()

        with patch.object(tab, "get_task", return_value=task):
            QTimer.singleShot(0, fill_dialog)
            tab.new.click()
            app.processEvents()
        self.assertEqual(states, [("浮蝶", False)])
        self.assertEqual(task._manual_frame.call_count, 2)
        task.get_player_position.assert_not_called()
        self.assertEqual((tab.route.name, tab.route.waypoint_id, tab.route.kibo.uuid),
                         ("南线", 1001005, self.item.uuid))
        self.assertEqual(tab.phase, "idle")
        tab.close()

    def test_delete_requires_confirmation_and_only_recycles_selected_route(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        other = self.store.create("南线", self.area, self.waypoint, self.item)
        tab = KiboRouteTab(self.store)
        tab.show()
        app.processEvents()
        key = self.route.directory.name
        tab.routes.setCurrentIndex(tab.routes.findData(key))
        task = SimpleNamespace(config={"刷闪路线": key})
        tab.executor = SimpleNamespace(current_task=None)

        def press(confirm):
            dialog = next(d for d in tab.findChildren(Dialog) if d.isVisible())
            (dialog.ok_button if confirm else dialog.cancel_button).click()

        def recycle(path):
            Path(path).rename(self.root / "recycled")
            return True

        with (patch.object(tab, "get_task", return_value=task),
              patch("src.data.kibo_routes.QFile", side_effect=lambda p: SimpleNamespace(
                  moveToTrash=lambda: recycle(p))) as move):
            QTimer.singleShot(0, lambda: press(False))
            tab.delete.click()
            move.assert_not_called()
            self.assertEqual(task.config["刷闪路线"], key)
            QTimer.singleShot(0, lambda: press(True))
            tab.delete.click()
            move.assert_called_once_with(str(self.route.directory.resolve()))
        self.assertEqual(self.store.folders(), [other.directory.name])
        self.assertEqual(tab.route.name, "南线")
        self.assertEqual(task.config["刷闪路线"], "")
        tab.close()

    def test_delete_rejects_paths_outside_route_library(self):
        with patch("src.data.kibo_routes.QFile.moveToTrash") as move:
            for key in ("..", "../source", str(self.root)):
                with self.assertRaises(ValueError):
                    self.store.delete(key)
            move.assert_not_called()

    def test_unreadable_minimap_falls_back_to_actual_map_position(self):
        task = Mock(_control=None)
        task._manual_frame.return_value = np.zeros((540, 960, 3), np.uint8)
        task.get_player_position.return_value = SimpleNamespace(area_id=self.area.id, x=self.start[0], z=self.start[1])
        route = ShinyRouteTask.create_route(task, "南线", self.item, self.store)
        self.assertEqual(route.waypoint_id, self.waypoint.id)
        task.get_player_position.assert_called_once()

    def test_single_minimap_fix_cannot_create_route_away_from_a_teleport(self):
        task = Mock(_control=None)
        scene = np.zeros((1080, 1920, 3), np.uint8)
        scene[35:211, 56:233] = cv2.imread(str(FIXTURES / "map/nightfall_spawn_minimap.png"))
        task._manual_frame.side_effect = [scene, np.zeros_like(scene)]
        task.get_player_position.return_value = SimpleNamespace(area_id=self.area.id, x=1200, z=900)
        store = Mock()
        with self.assertRaises(RouteNavigationError):
            ShinyRouteTask.create_route(task, "南线", self.item, store)
        store.create.assert_not_called()

    def test_foreground_debug_job_restores_overlay_after_failure(self):
        task = Mock()
        task.executor.method = Mock(spec=ForegroundBitBltCaptureMethod)
        overlay = Mock()
        app = SimpleNamespace(overlay_window=overlay, ok_config={"use_overlay": True})
        with (patch("src.tasks.onetime.shiny_route_task.og", SimpleNamespace(app=app)),
              self.assertRaises(TaskDisabledException), ShinyRouteTask.watching(task)):
            overlay.set_boxes_enabled.assert_called_once_with(False)
            raise TaskDisabledException()
        self.assertTrue(app.ok_config["use_overlay"])
        self.assertEqual([c.args for c in overlay.set_boxes_enabled.call_args_list], [(False,), (True,)])


class TestMovementObservations(unittest.TestCase):
    def test_minimap_keeps_camera_and_body_separate_after_turning_in_place(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[55:192, 77:214] = cv2.imread(str(FIXTURES / "map/turned_camera_minimap.png"))
        for size in ((1920, 1080), (1280, 720), (2560, 1440)):
            scaled = cv2.resize(frame, size)
            self.assertAlmostEqual(minimap_heading(scaled, camera=True), 85, delta=3)
            self.assertAlmostEqual(minimap_heading(scaled), 46, delta=5)
        self.assertIsNone(minimap_heading(np.zeros_like(frame), camera=True))

    def test_takeoff_aligns_camera_even_if_body_already_faces_departure(self):
        task, keys = Mock(), Mock()
        task._face_departure = ShinyRouteTask._face_departure.__get__(task)
        task.loop.side_effect = [range(4), [4]]
        locator = Mock()
        locator.locate.return_value = (0, 0)
        locator.area.projection.rotation_deg = 0
        poses = [RoutePose((0, 0), True), RoutePose((5, 0), True)]

        def heading(frame, *, camera=False):
            return (0, 36, 72, 90)[frame] if camera else 90

        with patch("src.tasks.kibo_routes.navigation.minimap_heading", side_effect=heading):
            ShinyRouteTask._face_takeoff(task, locator, poses, (5, 0), None, keys)
        self.assertGreater(task._route_turn.call_count, 0)
        self.assertTrue(all(dx > 0 and dy == 0 for (dx, dy), _ in task._route_turn.call_args_list))
        self.assertNotIn(call("w"), keys.set.call_args_list)

    def test_heading_reads_rotated_player_chevrons_at_different_resolutions(self):
        for fixture, expected in (("forest_node", 232), ("nightfall_spawn", 0)):
            frame = np.zeros((1080, 1920, 3), np.uint8)
            frame[35:211, 56:233] = cv2.imread(str(FIXTURES / f"map/{fixture}_minimap.png"))
            for size in ((1920, 1080), (2560, 1440), (1280, 720)):
                heading = minimap_heading(cv2.resize(frame, size))
                self.assertIsNotNone(heading)
                self.assertLess(abs((heading - expected + 180) % 360 - 180), 14)
        self.assertIsNone(minimap_heading(np.zeros_like(frame)))

    def test_lookahead_keeps_order_at_hairpin(self):
        poses = [RoutePose(p, False) for p in ((0, 0), (0, 8), (2, 8), (2, 0))]
        line = RecordedLine(poses)
        # Despite being on top of the return branch, there are two bends still ahead.
        np.testing.assert_allclose(line.steer((2, 4), 6), (0, 8))
        self.assertEqual(line.edge, 0)
        np.testing.assert_allclose(line.steer((0, 8), 6), (2, 8))
        np.testing.assert_allclose(line.steer((2, 8), 4), (2, 4))

    def test_dismount_inertia_can_pass_nearby_samples_but_not_the_next_turn(self):
        poses = [RoutePose(p, False) for p in ((0, 0), (1, 0), (3, 0), (10, 0), (10, 3))]
        line = RecordedLine(poses)
        line.join_after_mount_change((6.8, 0.3))
        self.assertEqual(line.edge, 2)
        np.testing.assert_allclose(line.steer((6.8, 0.3), 5), (10, 0))
        line = RecordedLine(poses)
        line.join_after_mount_change((10, 2.6))
        self.assertEqual(line.edge, 0)

    def test_airborne_bend_rejoins_the_next_edge_instead_of_circling_a_missed_fix(self):
        points = [(-608.46, -49.65), (-606.89, -51.20), (-603.23, -52.78), (-600.58, -52.37)]
        line = RecordedLine([RoutePose(p, True) for p in points])
        target = line.steer((-604.1, -49.2), 6)
        self.assertEqual(line.edge, 1)
        np.testing.assert_allclose(target, points[-1])
        # A slightly wider take-off crosses two fixes before returning to the corridor.
        points = [(-610.52, -48.32), *points, (-598.36, -51.81)]
        line = RecordedLine([RoutePose(p, True) for p in points])
        target = line.steer((-602.3, -50.7), 7)
        self.assertGreaterEqual(line.edge, 3)
        np.testing.assert_allclose(target, points[-1])
        hairpin = RecordedLine([RoutePose(p, True) for p in ((0, 0), (0, 5), (5, 5), (0, 0))])
        hairpin.steer((4, 5), 6)
        self.assertEqual(hairpin.edge, 0)

    def test_dense_samples_keep_forward_held_across_every_waypoint(self):
        poses = [RoutePose((0, z), False) for z in range(0, 21, 2)]
        device = Mock()
        task = Mock()
        frames = [(0, z) for z in np.arange(0, 21, 0.8)]
        clock = iter(np.arange(0, 8, 0.09))
        task.active_time.side_effect = lambda: next(clock)
        task.loop.return_value = iter(frames)
        locator = Mock(position=(0, 0))
        locator.locate.side_effect = lambda f, **_: f
        locator.area.projection.rotation_deg = 0
        icon = Mock()
        icon.find.return_value = None
        with RouteKeys(device, lambda: True) as keys, patch(
            "src.tasks.kibo_routes.navigation.minimap_heading", return_value=0,
        ), patch("src.tasks.kibo_routes.navigation.hunt_view", side_effect=lambda f: f):
            ShinyRouteTask._follow_line(task, locator, poses, (0, 20), icon, keys)
            self.assertEqual(keys.held, {"w"})
        device.send_key_down.assert_called_once_with("w", activate=False)
        device.send_key_up.assert_called_once_with("w")

    def test_flight_climbs_towards_and_then_above_the_pin(self):
        poses = [RoutePose((0, 20), True, meters=round(math.hypot(20, h)), lift=1)
                 for h in (-45, -35, -25, -15, -5, 0, 5, 15, 25, 35)]
        guide = FlightControl(Mock(), poses, (0, 0))
        # Extra slant range means too low before the crossing and too high after it.
        self.assertLess(guide.range_error((0, 20), poses[0].meters+4, poses[0], poses[0], 0), 0)
        self.assertGreater(guide.range_error((0, 20), poses[-1].meters+4, poses[-1], poses[-1], 0), 0)

    def test_early_dismount_needs_measured_height_and_a_path_through_the_release_point(self):
        poses = [RoutePose((0, z), True, meters=20) for z in range(0, 31, 2)]
        for error, release, expected in ((0.4, (0, 31), True), (4.0, (0, 31), False), (0.4, (5, 30), False)):
            task, flight, keys, icon = Mock(), Mock(), Mock(), Mock()
            task.loop.return_value = [(0, z) for z in range(31)]
            task.active_time.side_effect = iter(np.arange(0, 8, 0.1))
            task._marker.return_value = ((480, 310), 20)
            icon.find.return_value = (480, 310)
            flight.in_motion.return_value = (0, 0)
            flight.range_error.return_value = error
            locator = Mock(position=(0, 0))
            locator.area.projection.rotation_deg = 0
            locator.locate.side_effect = lambda frame, **_: frame
            with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0), patch(
                "src.tasks.kibo_routes.navigation.hunt_view", side_effect=lambda frame: frame,
            ):
                result = ShinyRouteTask._follow_line(task, locator, poses, (0, 50), icon, keys, flight,
                                                      dismount_at=release)
            self.assertEqual(result, expected)
            if expected:
                self.assertLess(locator.locate.call_args.args[0][1], 28)

    def test_untracked_flight_clears_a_stall_and_dismounts_on_the_recorded_course(self):
        task, flight, keys = Mock(), Mock(), Mock()
        poses = [RoutePose((0, z), True) for z in range(0, 31, 2)]
        task.loop.return_value = [(0, z) for z in [*range(6), *([5] * 30), *range(6, 31)]]
        task.active_time.side_effect = iter(np.arange(0, 10, 0.1))
        flight.in_motion.side_effect = lambda frame, *_: (int(frame[1] == 5), 0)
        locator = Mock(position=(0, 0))
        locator.area.projection.rotation_deg = 0
        locator.locate.side_effect = lambda frame, **_: frame
        with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0), patch(
            "src.tasks.kibo_routes.navigation.hunt_view", side_effect=AssertionError("looked for a pin"),
        ):
            self.assertTrue(ShinyRouteTask._follow_line(task, locator, poses, (0, 50), None, keys, flight,
                                                        dismount_at=(0, 31)))
        commands = keys.set.call_args_list
        stalled = commands[5:36]
        self.assertEqual(stalled[0], call("w", "space"))
        released = stalled.index(call("w"))
        self.assertIn(call("w", "space"), stalled[released+1:])  # one clearance probe
        self.assertEqual(stalled[-8:], [call("w")] * 8)
        task._marker.assert_not_called()
        flight.range_error.assert_not_called()

    def test_blocked_climb_and_level_rejoin_back_away_and_rise_once_before_resuming(self):
        for lift in (0, 1):
            with self.subTest(lift=lift):
                task, flight, keys = Mock(), Mock(), Mock()
                poses = [RoutePose((0, z), True, lift=lift) for z in (0, 6, 30)]
                task.loop.return_value = [(0, z) for z in [0, 3, *([5] * 68), *range(6, 31)]]
                task.active_time.side_effect = iter(np.arange(0, 20, 0.1))
                flight.in_motion.return_value = lift, 0
                locator = Mock(position=(0, 0))
                locator.area.projection.rotation_deg = 0
                locator.locate.side_effect = lambda frame, **_: frame
                with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
                    ShinyRouteTask._follow_line(task, locator, poses, poses[-1].xz, None, keys, flight)
                groups = [key for key, _ in groupby(keys.set.call_args_list)]
                start = groups.index(call("s", "space"))
                self.assertEqual(groups[start + 1], call("space"))
                self.assertEqual(groups.count(call("s", "space")), 1)
                forward = call("w", "space") if lift else call("w")
                self.assertIn(forward, groups[start + 2:])

    def test_untracked_moving_dismount_accepts_a_stop_at_the_measured_release(self):
        poses = [RoutePose((0, z), True) for z in (0, 10)]
        for release, stopped, expected in [((0, 13), (0, 13), True), ((4, 10), (0, 10), False)]:
            task, keys, flight = Mock(), Mock(), Mock()
            locator = Mock(position=stopped)
            locator.area.projection.rotation_deg = 0
            locator.locate.return_value = stopped
            task.loop.return_value = range(20)
            task.active_time.side_effect = iter(np.arange(0, 5, 0.1))
            flight.in_motion.return_value = 0, 0
            with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
                result = ShinyRouteTask._follow_line(task, locator, poses, stopped, None, keys, flight,
                                                     dismount_at=release)
            self.assertIs(result, expected)

    def test_untracked_hover_and_landing_use_only_landmarks(self):
        frame = cv2.imread(str(FIXTURES / "kibo/shiny_field.jpg"))
        pose = RoutePose((4, 5), True, meters=10, marker=(480, 300), scene=encode_scene(scene_image(frame)))
        task, keys = Mock(), Mock()
        task.loop.return_value = [frame] * 5
        locator = Mock()
        locator.locate.return_value = pose.xz
        flight = FlightControl(task, [pose], (10, 9))
        ShinyRouteTask._settle_flight(task, locator, pose, None, keys, flight, vertical=True)
        task.active_time.side_effect = [0., 0.25, 0.6]
        ShinyRouteTask._landed(task, locator, pose, None)
        task._marker.assert_not_called()
        task._distance_label.assert_not_called()

    def test_hover_with_correct_range_adjusts_pitch_without_climbing(self):
        pose = RoutePose((0, 8), True, meters=15, marker=(480, 240), lift=1)
        task, keys, locator = Mock(), Mock(), Mock()
        locator.locate.return_value = pose.xz
        task.loop.return_value = range(3)
        task._marker.side_effect = [((480, 190), 15), ((480, 240), 15), ((480, 240), 15)]
        flight = FlightControl(task, [pose], (0, 0))
        ShinyRouteTask._settle_flight(task, locator, pose, Mock(), keys, flight, vertical=True)
        self.assertEqual(task._route_turn.call_args_list, [call(0, -50)])
        self.assertTrue(all(command == call() for command in keys.set.call_args_list))

    def test_short_hover_correction_waits_for_drift_to_stop(self):
        task, locator, keys = Mock(), Mock(), Mock()
        pose = RoutePose((0, 8), True, meters=15, marker=(480, 240))
        locator.locate.side_effect = [(0, 4), pose.xz, pose.xz]
        task._resting_position.side_effect = [(0, 4), pose.xz]
        task.loop.return_value = range(3)
        task._marker.return_value = ((480, 240), 15)
        flight = FlightControl(task, [pose], (0, 0))
        ShinyRouteTask._settle_flight(task, locator, pose, Mock(), keys, flight)
        task._pulse.assert_called_once_with(("w",), 0.2)
        self.assertEqual(task._resting_position.call_count, 2)
        task._follow_line.assert_not_called()

    def test_unmeasurable_hover_releases_the_probe_and_keeps_its_reference(self):
        pose = RoutePose((0, 8), True, scene=b"reference", lift=1)
        task, keys, locator, flight = Mock(), Mock(), Mock(), Mock(site=(0, 0))
        locator.locate.return_value = pose.xz
        task.loop.return_value = range(12)
        task.active_time.side_effect = iter(i/10 for i in range(12))
        flight.range_error.return_value = None
        match = flight.scenery.return_value
        match.rotation_and_parallax.return_value = np.zeros(2), 10
        match.vertical_steps.return_value = None
        with self.assertRaises(RouteNavigationError):
            ShinyRouteTask._settle_flight(task, locator, pose, None, keys, flight, vertical=True)
        self.assertIn(call("space"), keys.set.call_args_list)
        self.assertEqual(keys.set.call_args_list[-6:], [call()] * 6)

    def test_short_airborne_correction_moves_backwards_with_the_camera_still(self):
        task, keys, flight = Mock(), Mock(), Mock()
        poses = [RoutePose((0, z), True) for z in (8, 0)]
        locator = Mock(position=poses[0].xz)
        locator.area.projection.rotation_deg = 0
        locator.locate.side_effect = lambda frame, **_: frame
        task.loop.return_value = [(0, z) for z in range(8, -1, -1)]
        task.active_time.side_effect = iter(np.arange(0, 5, 0.1))
        flight.in_motion.return_value = 0, 0
        with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
            ShinyRouteTask._follow_line(task, locator, poses, (0, 0), None, keys, flight)
        commands = keys.set.call_args_list
        first_release = commands.index(call())
        self.assertGreater(first_release, 0)
        self.assertEqual(commands[:first_release], [call("s")] * first_release)
        task._route_turn.assert_not_called()

    def test_airborne_arrival_releases_the_brake_between_probes_while_still_gliding(self):
        task, keys, flight = Mock(), Mock(), Mock()
        poses = [RoutePose((0, 0), True), RoutePose((0, 30), True)]
        locator = Mock(position=poses[0].xz)
        locator.area.projection.rotation_deg = 0
        locator.locate.side_effect = lambda frame, **_: frame
        task.loop.return_value = [(0, z) for z in (*range(31), *([30] * 15))]
        task.active_time.side_effect = iter(np.arange(0, 8, 0.1))
        flight.in_motion.return_value = 0, 0
        with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
            ShinyRouteTask._follow_line(task, locator, poses, (0, 30), None, keys, flight, stop_at_end=True)
        self.assertIn(call("w"), keys.set.call_args_list)
        self.assertIn(call(), keys.set.call_args_list)
        pulses = [len(list(group)) for command, group in groupby(keys.set.call_args_list) if command == call("s")]
        self.assertTrue(pulses)
        self.assertLessEqual(max(pulses), 2)

    def test_flight_recovers_an_overshot_corner_without_turning_or_lifting(self):
        task, keys, flight = Mock(), Mock(), Mock()
        poses = [RoutePose(p, True, lift=1) for p in ((0, 0), (0, 10), (10, 10))]
        locator = Mock(position=(0, 0))
        locator.area.projection.rotation_deg = 0
        locator.locate.side_effect = lambda frame, **_: frame
        # A delayed fix puts the mount past a right-angle bend. It must first go back.
        task.loop.return_value = [(0, 0), (0, 3), (0, 6), (0, 15), (0, 16), (0, 15),
                                  (0, 10), (3, 10), (6, 10), (9, 10)]
        task.active_time.side_effect = iter(np.arange(0, 5, 0.16))
        flight.in_motion.return_value = 1, 0
        with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
            ShinyRouteTask._follow_line(task, locator, poses, (10, 10), None, keys, flight)
        self.assertIn(call("s"), keys.set.call_args_list)
        self.assertNotIn(call("s", "space"), keys.set.call_args_list)
        task._face_departure.assert_called_once()

    def test_takeoff_and_slow_forward_climb_do_not_request_a_stationary_hover(self):
        # These fixes from a moving take-off contain two sub-metre runs and a camera tilt.
        xz = [(-612.15, -49.07), (-611.33, -48.75), (-610.06, -48.05), (-608.06, -47.19),
              (-606.19, -46.31), (-606.13, -45.51), (-605.95, -44.90), (-604.88, -44.33)]
        poses = [RoutePose(p, True, meters=m, scene=bytes([i]), lift=int(i >= 2))
                 for i, (p, m) in enumerate(zip(xz, [136, 136, 134, 132, 130, 129, 129, 128], strict=True))]
        self.assertEqual(list(_flight_hovers(poses)), [])

    def test_stationary_hover_requires_vertical_motion_and_accepts_old_recordings(self):
        poses = [RoutePose((x, 1), True, lift=1) for x in (0, 1.0, 1.8, 2.0, 2.12, 2.14, 3.0)]
        self.assertEqual(list(_flight_hovers(poses)), [(2, 5)])
        # An old route can still show a vertical displacement without a lift key.
        a = RoutePose((1, 2), True, meters=60, scene=b"first")
        b = RoutePose((1.05, 2), True, meters=63, scene=b"last")
        self.assertEqual(list(_flight_hovers([a, b])), [(0, 1)])
        b = RoutePose(b.xz, True, scene=b"last")
        with patch("src.tasks.kibo_routes.navigation.Scenery.decode") as decode:
            match = decode.return_value.match.return_value
            match.rotation_and_parallax.side_effect = [((10, 25), 0.4), ((1, 2), 3.1)]
            self.assertEqual(list(_flight_hovers([a, b])), [])
            self.assertEqual(list(_flight_hovers([a, b])), [(0, 1)])

    def test_navigation_failure_distinguishes_lost_fixes_from_a_stalled_leg(self):
        poses = [RoutePose(p, False) for p in ((0, 0), (0, 12))]
        for fix, reason in ((None, "小地图定位中断"), ((0, 0), "连续 6 秒")):
            with self.subTest(fix=fix), patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0):
                task, keys, locator = Mock(), Mock(), Mock(position=(0, 0))
                task.tr = str
                task.loop.return_value = range(10)
                task.active_time.side_effect = iter(range(20))
                locator.locate.return_value = fix
                locator.area.projection.rotation_deg = 0
                with self.assertRaisesRegex(RouteNavigationError, reason) as stopped:
                    ShinyRouteTask._follow_line(task, locator, poses, poses[-1].xz, None, keys)
                self.assertEqual(keys.set.call_args, call())
                if fix is not None:
                    self.assertIsInstance(stopped.exception, RoutePathBlocked)
                    self.assertIn("0.0, 12.0", str(stopped.exception))
                else:
                    self.assertNotIsInstance(stopped.exception, RoutePathBlocked)

    def test_ground_steering_releases_a_persistent_target_lock_before_rejoining(self):
        poses = [RoutePose((0., z), False) for z in (0., 20.)]
        for still_locked in (True, False):
            with self.subTest(still_locked=still_locked):
                task, keys = Mock(), Mock()
                locator = Mock(position=(0., 0.))
                locator.area.projection.rotation_deg = 0
                locator.locate.side_effect = lambda frame, **_: frame
                task.active_time.side_effect = iter(np.arange(0, 8, 0.2))
                task.loop.return_value = [(0., 0.)] * 9 + [(0., 7.), (0., 19.5)]
                confirmation = task.next_frame.return_value
                def lock_visible(frame):
                    if frame is confirmation:
                        self.assertEqual(keys.set.call_args, call())
                        return still_locked
                    return True
                with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=90.), patch(
                    "src.tasks.kibo_routes.navigation.has_kibo_target_lock", side_effect=lock_visible,
                ):
                    ShinyRouteTask._follow_line(task, locator, poses, poses[-1].xz, None, keys)
                task.next_frame.assert_called()
                if still_locked:
                    task.middle_click.assert_called_once()
                    task._face_departure.assert_called_once()
                else:
                    task.middle_click.assert_not_called()
                    task._face_departure.assert_not_called()

    def test_steering_converges_with_delayed_heading_and_different_sensitivities(self):
        for flying, sensitivity in ((True, 0.065), (True, 0.145), (False, 0.045), (False, 0.22)):
            steer = RouteSteering(flying)
            pending = deque()
            heading = 0.
            for step in range(60):
                now = step * 0.1
                while pending and now - pending[0][0] >= steer.delay:
                    heading += pending.popleft()[1] * sensitivity
                dx = steer.turn(now, 0.1, heading, 85)
                if dx:
                    steer.sent(now, dx)
                    pending.append((now, dx))
                if step >= 40:
                    self.assertAlmostEqual(heading, 85, delta=2.2)
                    self.assertEqual(dx, 0)

    def test_pin_guides_turns_except_when_clamped_below_the_airborne_player(self):
        self.assertGreater(_pin_yaw_error((0, 0), (0, 50), 0, (790, 270)), 25)
        self.assertLess(_pin_yaw_error((0, 0), (0, 50), 0, (170, 270)), -25)
        self.assertIsNone(_pin_yaw_error((0, 0), (0, 15), 5, (491, 446)))

    def test_flight_detour_holds_its_course_with_the_pin_off_to_one_side(self):
        task, flight, icon = Mock(), Mock(), Mock()
        poses = [RoutePose((0, z), True) for z in (0, 10, 20, 30)]
        task.loop.return_value = [(0, z) for z in range(31)]
        task.active_time.side_effect = iter(np.arange(0, 8, 0.1))
        flight.in_motion.return_value = (0, 0)
        icon.find.return_value = (265, 145)
        locator = Mock(position=(0, 0))
        locator.area.projection.rotation_deg = 0
        locator.locate.side_effect = lambda frame, **_: frame
        with patch("src.tasks.kibo_routes.navigation.minimap_heading", return_value=0), patch(
            "src.tasks.kibo_routes.navigation.hunt_view", side_effect=lambda frame: frame,
        ):
            ShinyRouteTask._follow_line(task, locator, poses, (-35, 45), icon, Mock(), flight)
        task._route_turn.assert_not_called()

    def test_held_keys_release_without_another_frame_and_on_exception(self):
        foreground, released = Event(), Event()
        foreground.set()
        device = Mock()
        device.send_key_up.side_effect = lambda _: released.set()
        with self.assertRaises(SpecialKiboFound), RouteKeys(device, foreground.is_set) as keys:
            keys.set("w", "space")
            keys.set("w")
            released.clear()
            foreground.clear()
            self.assertTrue(released.wait(1))
            foreground.set()
            keys.set("w")
            raise SpecialKiboFound()
        self.assertEqual([c.args[0] for c in device.send_key_up.call_args_list], ["space", "w", "w"])

    def test_minimap_fixes_world_position_across_resolutions_and_rejects_hidden_map(self):
        mini = cv2.imread(str(FIXTURES / "map/forest_node_minimap.png"))
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[35:211, 56:233] = mini
        area = map_catalog()[100000]
        spawn = area.waypoint(1000003).spawn_xz
        for size in ((1920, 1080), (2560, 1440), (1280, 720)):
            locator = MinimapLocator(area, (spawn[0]+4, spawn[1]-6))
            pos = locator.locate(cv2.resize(frame, size))
            self.assertIsNotNone(pos)
            self.assertLess(math.dist(pos, spawn), 1.7)
            self.assertIsNone(locator.locate(np.zeros_like(frame)))

    def test_stationary_time_drops_out_and_ground_bend_stays(self):
        recorder = RouteRecorder()
        positions = [(0, 0)]*90 + [(2, 0), (4, 0), (6, 0), (6, 2), (6, 4)]
        for p in positions:
            recorder.observe(p, False, False, None, None, None)
        self.assertEqual([p.xz for p in recorder.finish()], [(0, 0), (6, 0), (6, 4)])

    def test_hovering_drops_animated_scenery_and_keeps_pitched_forward_climb(self):
        recorder = RouteRecorder()
        frame = np.zeros((270, 480), np.uint8)
        with patch("src.tasks.kibo_routes.navigation.Scenery") as scenery:
            scenery.return_value.match.return_value.rotation_and_parallax.return_value = ((0, 1), 3)
            for _ in range(12):
                recorder.observe((0, 0), True, False, 40, (480, 270), frame)
            self.assertEqual(len(recorder.path), 1)
            recorder.observe((0, 0), True, False, 40, (480, 279), frame, steering=True)
        self.assertEqual(len(recorder.path), 2)

    def test_vertical_feedback_separates_pitch_from_measured_mount_speed(self):
        points = np.random.default_rng(18).uniform((86, 54), (396, 219), (65, 2))
        fields = _rotation_fields(points)
        depth_flow = np.column_stack((np.zeros(65), np.linspace(1, 9, 65)))
        for speed in (0.5, 1.5):
            goal = points + 3*depth_flow + fields @ [3, -2]
            after = points + speed*depth_flow + fields @ [1, 2]
            ids = np.arange(len(points))
            steps = SceneMatch(ids, goal, points).vertical_steps(SceneMatch(ids, goal, after))
            self.assertAlmostEqual(steps, (3-speed)/speed, delta=0.35)

    def test_distance_ocr_gap_interpolates_only_between_measured_flight_poses(self):
        poses = (RoutePose((36, 0), True, meters=45), RoutePose((30, 0), True, meters=4),
                 RoutePose((24, 0), True, meters=36), RoutePose((15, 0), False), RoutePose((15, 0), True))
        recovered = _flight_ranges(RouteSegment((0, 0), poses))
        self.assertEqual(recovered[1].meters, 40)
        self.assertIsNone(recovered[-1].meters)
        self.assertEqual(poses[1].meters, 4)

    def test_extra_ocr_digit_cannot_command_a_large_altitude_change(self):
        poses = tuple(RoutePose((0, z), True, meters=m)
                      for z, m in ((48, 51), (46, 49), (44, 746), (42, 45), (40, 43)))
        clean = _flight_ranges(RouteSegment((0, 0), poses))
        self.assertEqual(clean[2].meters, 47)
        flight = FlightControl(Mock(), clean, (0, 0))
        pose = clean[2]
        frame = object()
        for _ in range(2):
            self.assertIsNone(flight.range_error(pose.xz, 746, pose, pose, 0, frame=frame))
        self.assertIsNone(flight.range_error(pose.xz, None, pose, pose, 0))
        self.assertIsNone(flight.range_error(pose.xz, 746, pose, pose, 0, frame=object()))
        self.assertAlmostEqual(flight.range_error(pose.xz, 47, pose, pose, 0, frame=object()), 0)


class TestHuntSequence(unittest.TestCase):
    def test_only_a_verified_combat_handoff_rejoins_a_nearby_start(self):
        task = Mock()
        task.tr = str
        task.loop.return_value = [object()]
        route = SimpleNamespace(area_id=100000)
        origin = (0, 0)
        with patch("src.tasks.kibo_routes.navigation.MinimapLocator") as make_locator:
            locator = make_locator.return_value
            locator.locate.return_value = (14.5, 0)
            with self.assertRaises(RouteNavigationError):
                ShinyRouteTask._position_at(task, route, origin)
            locator.locate.return_value = (40, 0)
            with self.assertRaises(RouteNavigationError):
                ShinyRouteTask._position_at(task, route, origin, after_combat=True)
            task._follow_line.assert_not_called()
            locator.locate.return_value = (14.5, 0)
            task._resting_position.side_effect = [(14.5, 0), (11.1, 0)]
            self.assertIs(ShinyRouteTask._position_at(task, route, origin, after_combat=True), locator)
            start, end = task._follow_line.call_args.args[1]
            self.assertEqual(start.xz, (14.5, 0))
            self.assertLess(math.dist(end.xz, origin), 14)
            self.assertLess(math.dist(end.xz, start.xz), 5)

    def test_player_arrow_over_selected_map_portrait(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[50:80, 1464:1494] = cv2.imread(str(FIXTURES / "kibo/selected_pin_header.png"))
        frame[478:602, 898:1022] = cv2.imread(str(FIXTURES / "kibo/overlapping_map_pin.webp"))
        icon = TrackedKiboIcon.from_detail(frame)
        self.assertIsNotNone(icon)
        self.assertEqual(icon.map_center, (0.5, 0.5))
        # The tracking portrait must still match a clean HUD pin after the map closes.
        field = np.zeros((540, 960, 3), np.uint8)
        field[230:244, 300:314] = cv2.resize(hunt_view(frame)[27:37, 734:744], (14, 14))
        self.assertEqual(icon.find(field), (307, 237))
        for name in ("overlapping_map_pin_center.png", "overlapping_map_pin_east.png"):
            frame[478:602, 898:1022] = cv2.imread(str(FIXTURES / "kibo" / name))
            self.assertEqual(TrackedKiboIcon.from_detail(frame).map_center, (0.5, 0.5))
        frame[505:575, 925:996] = 0
        self.assertIsNone(TrackedKiboIcon.from_detail(frame))

    def test_dismount_does_not_remount_when_altitude_hints_linger(self):
        task = Mock(lang=LangAccessor())
        task.loop.return_value = [object(), object()]
        task._riding.side_effect = lambda frame: ShinyRouteTask._riding(task, frame)
        task.active_time.return_value = 10
        task.ocr.side_effect = [[SimpleNamespace(name=word) for word in ("提升高度", "降低高度", action)]
                                for action in ("退出骑乘", "骑乘")]
        self.assertTrue(ShinyRouteTask._set_mounted(task, False))
        task.send_key.assert_called_once()

    def test_first_page_retries_same_portrait_until_expected_site(self):
        task = Mock()
        route = SimpleNamespace(sites=((5, 5), (40, 40)), kibo=SimpleNamespace(name="test"), area_id=100000)
        task.loop = lambda **_: range(6)
        task.tr = str
        icon = object()
        titles = iter(["first", "ambiguous OCR", "first", "first", "first", "first"])
        def districts(_):
            yield next(titles)
            self.fail("turned the page after identifying the portrait")
        task.exploration_districts.side_effect = districts
        task._select_site.side_effect = lambda *a, **kw: ShinyRouteTask._select_site(task, *a, **kw)
        task.track_kibo.side_effect = [None, NoTrackableKibo(), KiboNotInDistrict(), None, None]
        task._detail_site.side_effect = [((70, 70), icon), ((5, 5), icon), ((41, 41), icon)]
        status = Mock()
        self.assertEqual(ShinyRouteTask._track_next(task, route, 1, status), ((41, 41), icon))
        self.assertEqual(task.track_kibo.call_args_list, [call(route.kibo)] * 5)
        self.assertEqual(task._cancel_tracking.call_count, 2)
        self.assertIn("不符", status.call_args_list[0].args[0])
        self.assertIn("重复", status.call_args_list[-1].args[0])
        task.teleport_to.assert_not_called()

    def test_unavailable_first_match_pins_the_district_found_on_a_later_page(self):
        task = Mock()
        route = SimpleNamespace(sites=(), kibo=SimpleNamespace(name="test"), area_id=100000)
        task.loop = lambda **_: range(2)
        task.tr = str
        visited = []
        def districts(_):
            for district in ("first", "second"):
                visited.append(district)
                yield district
            self.fail("searched beyond the matched portrait")
        task.exploration_districts.side_effect = districts
        task._select_site.side_effect = lambda *a, **kw: ShinyRouteTask._select_site(task, *a, **kw)
        task.track_kibo.side_effect = [KiboNotInDistrict(), NoTrackableKibo(), None]
        task._detail_site.return_value = ((10, 20), object())
        self.assertEqual(ShinyRouteTask._track_next(task, route, 0, Mock()), task._detail_site.return_value)
        self.assertEqual(visited, ["first", "second", "first", "second"])
        self.assertEqual(task.track_kibo.call_count, 3)
        self.assertEqual(task._tracking_district, (1, "second"))

    def test_replay_transit_needs_two_consecutive_confirmations_of_another_recorded_site(self):
        task = Mock(tr=str)
        route = SimpleNamespace(sites=((1, 2), (30, 40)), kibo=SimpleNamespace(name="test"))
        icon = object()
        later = (route.sites[1], icon)
        task.loop.return_value = range(5)
        task._select_site.side_effect = [later, NoTrackableKibo(), ((90, 70), icon), later, later]
        self.assertEqual(ShinyRouteTask._track_next(task, route, 0, Mock(), allow_transit=True), later)
        self.assertEqual(task._select_site.call_count, 5)
        self.assertEqual(task._cancel_tracking.call_count, 3)

    def test_wrong_automatic_switch_discovers_the_portrait_at_the_new_origin(self):
        task = Mock()
        route = SimpleNamespace(sites=((1, 2), (30, 40)), kibo=SimpleNamespace(name="test"), area_id=100000)
        task.loop = lambda **_: range(2)
        task.tr = str
        task._tracking_district = (1, "previous district")
        task._active_site.return_value = ((90, 80), object())
        task.exploration_districts.return_value = ["current district"]
        task._select_site.side_effect = lambda *a, **kw: ShinyRouteTask._select_site(task, *a, **kw)
        task._detail_site.return_value = (route.sites[1], object())
        previous = object()
        self.assertEqual(ShinyRouteTask._track_next(task, route, 1, Mock(), previous_icon=previous),
                         task._detail_site.return_value)
        task._active_site.assert_called_once_with(map_catalog()[route.area_id], previous)
        task._cancel_tracking.assert_called_once()
        self.assertEqual(task._tracking_district, (0, "current district"))

    def test_segment_preview_uses_saved_route_without_opening_tracker(self):
        route, task = Mock(), Mock()
        a, b = RoutePose((0, 0), False, marker=(480, 270)), RoutePose((8, 4), False)
        site = (14, 8)
        route.segment.return_value = RouteSegment(site, (a, b))
        route.start.return_value = task._position_at.return_value.position = a.xz
        task._set_mounted.return_value = True
        task._resting_position.side_effect = [b.xz, site]
        task.replay_segment.side_effect = lambda *args: ShinyRouteTask.replay_segment(task, *args)
        ShinyRouteTask.preview_segment(task, route, 2)
        task._manual_frame.assert_called_once()
        task._position_at.assert_called_once_with(route, a.xz)
        recorded, approach = task._follow_line.call_args_list
        self.assertEqual(recorded.args[1:4], ([a, b], site, None))
        self.assertEqual(approach.args[1:4], ([b, RoutePose(site, False)], site, None))
        task._track_next.assert_not_called()
        task._aim_at_marker.assert_not_called()
        route.segment.assert_called_once_with(2)

    def test_preview_rejects_a_wrong_origin_before_moving(self):
        route, task, status = Mock(), Mock(), Mock()
        task._position_at.side_effect = RouteNavigationError("wrong origin")
        task.replay_segment.side_effect = lambda *args: ShinyRouteTask.replay_segment(task, *args)
        with self.assertRaisesRegex(RouteNavigationError, "wrong origin"):
            ShinyRouteTask.preview_segment(task, route, 0, status)
        status.assert_called_once()
        task._set_mounted.assert_not_called()
        task._follow_line.assert_not_called()
        task._track_next.assert_not_called()

    def test_complete_laps_return_to_fixed_node_in_order(self):
        task, route = Mock(), Mock()
        task.loop = lambda **_: range(2)
        task.tr = str
        route.area_id, route.waypoint_id, route.sites = 100000, 1000003, [(1, 0), (2, 0)]
        first, second = (RouteSegment(site, (RoutePose(site, False),)) for site in route.sites)
        task._clear_site.return_value = False
        route.segment.side_effect = [first, second]
        ShinyRouteTask.run_route(task, route)
        events = [c for c in task.mock_calls if c[0] in ("teleport_to", "replay_segment", "_clear_site")]
        self.assertEqual(events, [call.teleport_to(100000, 1000003), call.replay_segment(route, 0, first),
                                  call._clear_site(), call.replay_segment(route, 1, second),
                                  call._clear_site()] * 2)
        task._position_at.assert_not_called()
        task._track_next.assert_not_called()
        task._select_site.assert_not_called()
        task._active_site.assert_not_called()

    def test_failed_teleport_fix_requires_matching_minimap_before_departure(self):
        task, route = Mock(), Mock()
        route.sites = [(10, 20)]
        task.loop.return_value = range(1)
        task.tr = str
        task.teleport_to.side_effect = MapLocalizationError("arrow covered")
        task._position_at.side_effect = RouteNavigationError("wrong origin")
        task.replay_segment.side_effect = lambda *args: ShinyRouteTask.replay_segment(task, *args)
        with self.assertRaisesRegex(RouteNavigationError, "wrong origin"):
            ShinyRouteTask.run_route(task, route)
        task._return_map_hud.assert_called_once()
        task._set_mounted.assert_not_called()
        task._clear_site.assert_not_called()

    def test_blocked_segment_restarts_once_until_a_lap_finishes(self):
        task, route = Mock(tr=str), Mock(sites=[(4, 8), (9, 12)])
        first, second = object(), object()
        route.segment.side_effect = (first, second)
        task.loop.return_value = range(4)
        task._clear_site.return_value = False
        blocked = RoutePathBlocked("ledge")
        task.replay_segment.side_effect = [None, blocked, None, None, blocked, blocked]
        with self.assertRaises(RoutePathBlocked):
            ShinyRouteTask.run_route(task, route)
        self.assertEqual([c.args[1] for c in task.replay_segment.call_args_list], [0, 1, 0, 1, 0, 0])
        self.assertEqual(task.teleport_to.call_count, 4)
        self.assertEqual(task._clear_site.call_count, 3)

    def test_obstacles_on_different_segments_each_get_one_recovery(self):
        task, route = Mock(tr=str), Mock(sites=[(1, 2), (3, 4)])
        task.loop.return_value = range(3)
        task._clear_site.return_value = False
        blocked = RoutePathBlocked("obstacle")
        task.replay_segment.side_effect = [blocked, None, blocked, None, None]
        ShinyRouteTask.run_route(task, route)
        self.assertEqual([c.args[1] for c in task.replay_segment.call_args_list], [0, 0, 1, 0, 1])
        self.assertEqual(task.teleport_to.call_count, 3)
        self.assertEqual(task._clear_site.call_count, 3)

    def test_blocked_route_with_lost_focus_does_not_start_a_new_lap(self):
        task, route = Mock(tr=str), Mock(sites=[(4, 8)])
        task.loop.return_value = range(2)
        task._can_drive.return_value = False
        task.replay_segment.side_effect = RoutePathBlocked("ledge")
        with self.assertRaises(RoutePathBlocked):
            ShinyRouteTask.run_route(task, route)
        task.teleport_to.assert_called_once()
        task._clear_site.assert_not_called()

    def test_melee_displacement_joins_a_nearby_takeoff_from_the_live_position(self):
        task, route = Mock(), Mock()
        here = (23., -31.)
        task.loop.return_value = [object()]
        route.area_id = 100000
        ground = RoutePose((0., 0.), False)
        air = RoutePose((1., 0.), True)
        segment = RouteSegment((25., 3.), (ground, air, RoutePose((25., 3.), False)))
        with patch("src.tasks.onetime.shiny_route_task.MinimapLocator") as make_locator:
            locator = make_locator.return_value
            locator.locate.return_value = here
            ShinyRouteTask._replay_after_combat(task, route, 1, segment)
            joined = task.replay_segment.call_args.args[2]
            self.assertEqual(joined.path, (RoutePose(here, False), RoutePose(here, True), *segment.path[1:]))
            self.assertEqual(segment.path[0], ground)
            self.assertEqual(joined.site, segment.site)
            task.replay_segment.assert_called_with(route, 1, joined, locator=locator, take_off=task._take_off_beyond_site)
            task._join_ground_path.assert_not_called()
            ledge = RouteSegment(segment.site, (RoutePose((-2.5, 0.), False), ground, *segment.path[1:]))
            ShinyRouteTask._replay_after_combat(task, route, 1, ledge)
            task.replay_segment.assert_called_with(route, 1, joined, locator=locator, take_off=task._take_off_beyond_site)
            locator.locate.return_value = (4., 4.)
            ShinyRouteTask._replay_after_combat(task, route, 1, ledge)
            self.assertEqual(task.replay_segment.call_args.kwargs["take_off"], task._take_off_near_site)
            for first in (RoutePose((0., 0.), False, jump=True), RoutePose((-4., 0.), False)):
                approach = RouteSegment(segment.site, (first, *segment.path[1:]))
                ShinyRouteTask._replay_after_combat(task, route, 1, approach)
                task.replay_segment.assert_called_with(route, 1, approach, locator=locator, take_off=None)
        self.assertEqual(task._join_ground_path.call_count, 2)

    def test_ground_rejoin_detours_around_a_blocked_approach_after_combat(self):
        task = Mock()
        locator = Mock(position=(0., 0.))
        task._follow_line.side_effect = [RouteNavigationError("obstacle"), None]
        with patch("src.tasks.onetime.shiny_route_task.RouteKeys"):
            ShinyRouteTask._join_ground_path(task, locator, (0., 15.))
        direct, detour = task._follow_line.call_args_list
        self.assertEqual([p.xz for p in direct.args[1]], [(0., 0.), (0., 15.)])
        self.assertEqual([p.xz for p in detour.args[1]], [(0., 0.), (6., 0.), (6., 15.), (0., 15.)])

    def test_cramped_takeoff_moves_aside_only_if_the_first_mount_fails(self):
        task = Mock()
        task.loop.side_effect = [[object()], [object()]]
        task._riding.side_effect = [False, False, False, True]
        self.assertTrue(ShinyRouteTask._take_off_near_site(task))
        task._pulse.assert_called_once_with(("d",), 0.70)
        self.assertEqual(task.send_key.call_count, 2)
        task.click.assert_not_called()

    def test_takeoff_without_the_menu_icon_requires_on_foot_controls(self):
        for riding, party, heading in ((False, True, 46.), (None, True, 46.),
                                       (False, False, 46.), (False, True, None)):
            with self.subTest(riding=riding, party=party, heading=heading):
                task = Mock()
                task._map_hud.return_value = False
                task._riding.side_effect = [riding, True]
                task.loop.return_value = [object()]
                with patch("src.tasks.onetime.shiny_route_task.read_team_hud", return_value=(party,)), patch(
                    "src.tasks.onetime.shiny_route_task.minimap_heading", return_value=heading,
                ):
                    mounted = ShinyRouteTask._take_off_near_site(task)
                self.assertEqual(mounted, riding is False and party and heading is not None)
                self.assertEqual(task.send_key.call_count, int(mounted))

    def test_takeoff_beyond_the_site_climbs_only_after_mounting(self):
        for mounted in (False, True):
            with self.subTest(mounted=mounted):
                task = Mock()
                task._take_off_near_site.return_value = mounted
                self.assertEqual(ShinyRouteTask._take_off_beyond_site(task), mounted)
                expected = [call(("s", "space"), 0.8), call(("space",), 4.5)] if mounted else []
                self.assertEqual(task._pulse.call_args_list, expected)

    def test_empty_site_scans_four_views_in_place_and_leaves(self):
        task = Mock()
        frame = np.zeros((540, 960, 3), np.uint8)
        task.next_frame.return_value = task.combat.acquire_target.return_value = frame
        task._search_view = ShinyRouteTask._search_view.__get__(task)
        with patch("src.tasks.onetime.shiny_route_task.minimap_heading", return_value=None):
            self.assertFalse(ShinyRouteTask._clear_site(task))
        task._set_mounted.assert_called_once_with(False)
        self.assertEqual(task._route_turn.call_args_list, [call(1170, 0)] * 3)
        self.assertEqual(task.combat.acquire_target.call_count, 4)
        self.assertEqual(task.sleep.call_args_list, [call(0.08)] * 3)
        task.combat.combat_once.assert_not_called()
        task.click.assert_not_called()
        task._pulse.assert_not_called()
        task.loop.assert_not_called()

    def test_combat_mid_sweep_resumes_remaining_views_once(self):
        task = Mock()
        task._search_view.side_effect = [False, True, False, False]
        # The second view locks east, then Combat leaves the camera facing west.
        with patch("src.tasks.onetime.shiny_route_task.minimap_heading", side_effect=[350, 80, 260, 170, 260]):
            self.assertTrue(ShinyRouteTask._clear_site(task))
        self.assertEqual(task._search_view.call_count, 4)
        self.assertEqual(task._route_turn.call_args_list, [call(1170, 0), call(-1170, 0), call(1170, 0)])
        task._pulse.assert_not_called()
        task.loop.assert_not_called()

    def test_ending_combat_during_a_cutscene_waits_for_the_field_without_input(self):
        hidden = np.zeros((540, 960, 3), np.uint8)
        field = hidden.copy()
        task = Mock(tr=str)
        task.loop.return_value = [hidden, hidden, field]
        task._map_hud.side_effect = lambda frame: frame is field
        self.assertIs(ShinyRouteTask._wait_for_field_after_combat(task), field)
        task.loop.assert_called_once_with(time_out=6, raise_if_time_out=False)
        task.loop.return_value = [hidden] * 2
        with self.assertRaises(RouteNavigationError):
            ShinyRouteTask._wait_for_field_after_combat(task)
        task._route_turn.assert_not_called()
        task.combat.acquire_target.assert_not_called()

    def test_final_view_waits_for_the_field_before_releasing_the_site(self):
        task = Mock()
        task._search_view.side_effect = [False, False, False, True]
        with patch("src.tasks.onetime.shiny_route_task.minimap_heading", return_value=None):
            ShinyRouteTask._clear_site(task)
        task._wait_for_field_after_combat.assert_called_once_with()

    def test_sweep_adapts_to_a_different_mouse_sensitivity_without_extra_turns(self):
        task = Mock()
        task._search_view.return_value = False
        with patch("src.tasks.onetime.shiny_route_task.minimap_heading", side_effect=[0, 120, 180, 270]):
            ShinyRouteTask._clear_site(task)
        self.assertEqual(task._route_turn.call_args_list, [call(1170, 0), call(585, 0), call(878, 0)])

    def test_sweep_stops_on_focus_loss(self):
        task = Mock(tr=str)
        task._search_view.return_value = False
        task._route_turn.return_value = False
        with patch("src.tasks.onetime.shiny_route_task.minimap_heading", return_value=None), self.assertRaises(RouteNavigationError):
            ShinyRouteTask._clear_site(task)
        task._search_view.assert_called_once()
        task._pulse.assert_not_called()

    def test_lock_on_a_neutral_kibo_dispatches_combat_before_any_attack(self):
        task = Mock()
        world = np.zeros((1080, 1920, 3), np.uint8)
        frame = world.copy()
        frame[246:334, 720:840] = cv2.imread(str(FIXTURES / "kibo/locked_butterfly.png"))
        task.combat.acquire_target.return_value = frame
        self.assertTrue(ShinyRouteTask._search_view(task, world))
        task.combat.acquire_target.assert_called_once_with()
        task.combat.combat_once.assert_called_once_with(raise_if_not_found=False)
        task.click.assert_not_called()
        task.sleep.assert_not_called()
        combat = ShinyRouteCombat.__new__(ShinyRouteCombat)
        combat.task = Mock(frame=frame)
        self.assertTrue(combat.detect_enter_combat())
        self.assertIs(ShinyRouteTask.combat_class, ShinyRouteCombat)

    def test_arrival_in_combat_dispatches_before_search_inputs(self):
        task = Mock()
        frame = np.zeros((540, 960, 3), np.uint8)
        with patch("src.tasks.onetime.shiny_route_task.battle_visible", return_value=True):
            self.assertTrue(ShinyRouteTask._search_view(task, frame))
        task.combat.combat_once.assert_called_once_with(raise_if_not_found=False)
        task.combat.acquire_target.assert_not_called()
        task._route_turn.assert_not_called()
        task.click.assert_not_called()

    def test_prolonged_lock_leaves_combat_only_while_the_target_is_visible(self):
        combat = ShinyRouteCombat.__new__(ShinyRouteCombat)
        combat.task = Mock()
        combat.state = SimpleNamespace(started_at=20.)
        combat.raise_not_in_combat = Mock(side_effect=RuntimeError("reposition"))
        combat.task.active_time.side_effect = [50., 70., 70.]
        with patch("src.tasks.onetime.shiny_route_task.has_kibo_target_lock", side_effect=[False, True]):
            self.assertTrue(combat.on_combat_check())
            self.assertTrue(combat.on_combat_check())
            with self.assertRaisesRegex(RuntimeError, "reposition"):
                combat.on_combat_check()
        combat.raise_not_in_combat.assert_called_once_with(ShinyRouteCombat.REPOSITION_REASON)

    def test_obstructed_target_moves_before_retry_and_stops_after_both_flanks(self):
        task = Mock(tr=str)
        task.combat.combat_once.return_value = True
        task.combat.last_result.reason = ShinyRouteCombat.REPOSITION_REASON
        with patch("src.tasks.onetime.shiny_route_task.has_kibo_target_lock", return_value=True):
            with self.assertRaises(RouteNavigationError):
                ShinyRouteTask._search_view(task, object())
            self.assertEqual(task.combat.combat_once.call_count, 3)
            self.assertEqual([c.args[0] for c in task._pulse.call_args_list],
                             [("s", "a"), ("w", "space"), ("s", "d"), ("w", "space")])
            task._pulse.reset_mock()
            task.next_frame.side_effect = SpecialKiboFound
            with self.assertRaises(SpecialKiboFound):
                ShinyRouteTask._search_view(task, object())
            task._pulse.assert_not_called()

    def test_hidden_hud_stops_search_before_input(self):
        task = Mock(tr=str)
        task._map_hud.return_value = False
        with self.assertRaises(RouteNavigationError):
            ShinyRouteTask._search_view(task, np.zeros((540, 960, 3), np.uint8))
        task.combat.acquire_target.assert_not_called()
        task.click.assert_not_called()

    def test_on_foot_hud_can_confirm_a_sweep_against_bright_sky(self):
        frame = np.zeros((540, 960, 3), np.uint8)
        for riding in (False, True, None):
            with self.subTest(riding=riding):
                task = Mock(tr=str)
                task._map_hud.return_value = False
                task._riding.return_value = riding
                task.combat.acquire_target.return_value = frame
                with patch("src.tasks.onetime.shiny_route_task.read_team_hud", return_value=(212, 214, 104)), patch(
                    "src.tasks.onetime.shiny_route_task.minimap_heading", return_value=100.,
                ):
                    if riding is False:
                        self.assertFalse(ShinyRouteTask._search_view(task, frame))
                        task.combat.acquire_target.assert_called_once_with()
                    else:
                        with self.assertRaises(RouteNavigationError):
                            ShinyRouteTask._search_view(task, frame)
                        task.combat.acquire_target.assert_not_called()

    def test_lock_star_on_neutral_kibos_and_after_unlocking(self):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        for name, locked in (("locked_butterfly", True), ("locked_purple_kibo", True), ("unlocked_butterfly", False)):
            frame[246:334, 720:840] = cv2.imread(str(FIXTURES / f"kibo/{name}.png"))
            for size in ((1920, 1080), (1280, 720), (2560, 1440)):
                with self.subTest(name=name, size=size):
                    self.assertEqual(has_kibo_target_lock(cv2.resize(frame, size)), locked)

    def test_combat_effect_is_not_a_target_lock(self):
        frame = np.zeros((540, 960, 3), np.uint8)
        frame[98:387, 352:477] = cv2.imread(str(FIXTURES / "kibo/combat_glow.webp"))
        self.assertFalse(has_kibo_target_lock(frame))

    def test_shiny_after_lock_on_stops_before_attack(self):
        task = Mock(tr=str)
        task.combat.acquire_target.side_effect = SpecialKiboFound
        with self.assertRaises(SpecialKiboFound):
            ShinyRouteTask._search_view(task, np.zeros((540, 960, 3), np.uint8))
        task.click.assert_not_called()
        task.combat.combat_once.assert_not_called()

    def test_attachment_marker_stops_first_frame_and_notifies(self):
        frame = cv2.imread(str(FIXTURES / "kibo/shiny_field.jpg"))
        candidates = list(special_kibo_markers(hunt_view(frame)))
        self.assertTrue(any(math.dist(p, (345, 295)) < 8 for p in candidates))
        task = Mock()
        task._map_text.return_value = []
        task._map_hud.return_value = False
        task.tr = str
        with self.assertRaises(SpecialKiboFound), ShinyRouteTask.watching(task):
            ShinyRouteTask._inspect_frame(task, frame)
            self.fail("An input after the first shiny frame must not run")
        task.executor.pause.assert_called_once()
        self.assertTrue(task.log_info.call_args.kwargs["notify"])
        self.assertIs(task.log_info.call_args.kwargs["images"], frame)

    def test_live_discovery_halo_stops_the_route_without_distance_ocr(self):
        # At 101 m the animated gold ring filled the gap below the badge's base.
        frame = np.zeros((1080, 1920, 3), np.uint8)
        frame[808:968, 732:884] = cv2.imread(str(FIXTURES / "kibo/shiny_gold_ring.png"))
        task = Mock()
        task.tr = str
        task._map_text.return_value = []
        with self.assertRaises(SpecialKiboFound), ShinyRouteTask.watching(task):
            ShinyRouteTask._inspect_frame(task, frame)
        task._map_text.assert_not_called()
        task.executor.pause.assert_called_once()
        self.assertIs(task.log_info.call_args.kwargs["images"], frame)

    def test_gold_background_without_ring_edge_still_needs_distance(self):
        view = np.zeros((540, 960, 3), np.uint8)
        crop = cv2.imread(str(FIXTURES / "kibo/shiny_gold_ring.png"))
        view[404:484, 366:442] = cv2.resize(crop, (76, 80), interpolation=cv2.INTER_AREA)
        rows, cols = np.ogrid[:540, :960]
        view[(cols - 402)**2 + (rows - 440)**2 >= 18**2] = (160, 230, 255)
        task = Mock(_watching=True, _control=None)
        task._map_text.return_value = []
        ShinyRouteTask._inspect_frame(task, view)
        task._map_text.assert_called_once()
        task._map_text.return_value = [object()]
        with self.assertRaises(SpecialKiboFound):
            ShinyRouteTask._inspect_frame(task, view)

    def test_flying_mount_wing_is_not_a_shiny_badge(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[34:118, 490:575] = cv2.imread(str(FIXTURES / "kibo/flying_wing.png"))
        self.assertFalse(shiny_badge_rim(view, 532, 61))
        task = Mock(_watching=True, _control=None)
        task._map_hud.return_value = False
        task._map_text.return_value = []
        ShinyRouteTask._inspect_frame(task, view)

    def test_party_slot_over_companion_does_not_stop_the_hunt(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[95:235, 835:953] = cv2.imread(str(FIXTURES / "kibo/party_slots.png"))
        task = Mock(_watching=True, _control=None)
        task._map_hud.return_value = True
        task._map_text.return_value = []
        ShinyRouteTask._inspect_frame(task, view)

    def test_visible_world_marker_beside_party_badges_still_stops_the_hunt(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[95:235, 835:953] = cv2.imread(str(FIXTURES / "kibo/party_slots.png"))
        source = hunt_view(cv2.imread(str(FIXTURES / "kibo/shiny_field.jpg")))
        view[141:191, 837:884] = source[274:324, 321:368]
        task = Mock(_watching=True, _control=None)
        task._map_hud.return_value = True
        task._map_text.return_value = []
        with self.assertRaises(SpecialKiboFound):
            ShinyRouteTask._inspect_frame(task, view)

    def test_combat_glow_does_not_stop_the_hunt(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[98:387, 352:477] = cv2.imread(str(FIXTURES / "kibo/combat_glow.webp"))
        task = Mock(_watching=True, _control=None)
        task._map_text.return_value = []
        ShinyRouteTask._inspect_frame(task, view)

    def test_grass_lit_by_rainbow_attack_does_not_stop_the_hunt(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[332:400, 77:145] = cv2.imread(str(FIXTURES / "kibo/rainbow_grass.png"))
        task = Mock(_watching=True, _control=None)
        task._map_text.return_value = []
        ShinyRouteTask._inspect_frame(task, view)

    def test_rider_against_the_sky_has_no_discovery_ring(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[260:352, 434:526] = cv2.imread(str(FIXTURES / "kibo/rider_sky.png"))
        self.assertFalse(special_kibo_alert(view))

    def test_discovery_ring_geometry_tolerates_a_matching_background_on_one_side(self):
        view = np.zeros((540, 960, 3), np.uint8)
        mint = (170, 245, 90)
        view[:, 495:] = mint
        cv2.circle(view, (480, 270), 22, mint, 3)
        cv2.circle(view, (480, 270), 12, (255, 255, 255), -1)
        cv2.rectangle(view, (478, 262), (482, 272), (0, 0, 255), -1)
        cv2.circle(view, (480, 277), 2, (0, 0, 255), -1)
        self.assertTrue(special_kibo_alert(view))

    def test_badge_ears_recognized_at_field_and_minimap_sizes(self):
        reference = hunt_view(cv2.imread(str(FIXTURES / "kibo/shiny_field.jpg")))
        badge = reference[268:325, 315:377]
        for scale in (0.55, 0.70, 0.85, 1.0, 1.18):
            with self.subTest(scale=scale):
                sample = cv2.resize(badge, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                view = np.zeros((540, 960, 3), np.uint8)
                x, y = (45, 32) if scale < 0.8 else (420, 240)
                h, w = sample.shape[:2]
                view[y:y+h, x:x+w] = sample
                expected = (x + 32 * scale, y + 26 * scale)
                candidates = special_kibo_markers(view, full_field=True)
                self.assertTrue(any(math.dist(p, expected) <= 3 for p in candidates))

    def test_character_sleeve_is_not_a_field_marker_even_near_a_distance_label(self):
        view = np.zeros((540, 960, 3), np.uint8)
        view[282:367, 467:544] = cv2.imread(str(FIXTURES / "kibo/character_sleeve.webp"))
        task = Mock(_watching=True, _control=None)
        task._map_text.return_value = [object()]
        ShinyRouteTask._inspect_frame(task, view)

    def test_cancelled_rerecord_never_replaces_a_saved_segment(self):
        route = SimpleNamespace(sites=((5, 3),), start=lambda _: (0, 0))
        task, store = Mock(), Mock()
        task.tr = str
        task._track_next.return_value = ((5, 3), object())
        task.loop = lambda **_: [None]
        control = RecordingControl()
        control.start.set()
        task._record_motion.side_effect = lambda *args: control.cancel.set()
        with self.assertRaises(TaskDisabledException):
            ShinyRouteTask.edit_segment(task, route, 0, control, Mock(), store)
        store.save_segment.assert_not_called()

    def test_cancel_and_shiny_release_held_keys(self):
        for exception in (TaskDisabledException(), SpecialKiboFound()):
            task = Mock()
            task.loop.side_effect = exception
            task.executor.interaction.send_key_down.return_value = True
            with self.assertRaises(type(exception)):
                ShinyRouteTask._pulse(task, ("w", "space"), 1)
            self.assertEqual([c.args[0] for c in task.executor.interaction.send_key_up.call_args_list],
                             ["space", "w"])
