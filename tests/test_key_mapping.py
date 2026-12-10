"""键盘录入使用 Qt 事件，发送端只记录调用，不向系统或游戏发键。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import og
from ok.ui.qt.settings.settings_page import SettingsPage
from pynput.keyboard import Key, KeyCode
from pynput.mouse import Button
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from src.gui import key_mapping_settings as ui
from src.interaction import cloud_game, game_interaction
from src.interaction.key_mapping import KEYS, SIDE_VKS, KeyMapping
from src.interaction.mouse import InputFocusError
from src.patches.key_mapping_settings_patch import install_key_mapping_settings_patch


class MappingTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "configs" / "keys.json"
        self.mapping = KeyMapping(self.path)
        for module in (ui, cloud_game, game_interaction):
            self.enterContext(patch.object(module, "key_mapping", self.mapping))

    def desktop(self):
        window = SimpleNamespace(hwnd=42, visible_monitors=[])
        with patch.object(game_interaction, "Controller"), patch.object(game_interaction, "MouseController"):
            device = game_interaction.GameInteraction(Mock(), window)
        self.enterContext(patch.object(game_interaction.win32gui, "GetForegroundWindow", return_value=42))
        self.activate = self.enterContext(patch("src.interaction.mouse.ensure_foreground", return_value=True))
        return device


class TestKeyMapping(MappingTest):
    def test_persist_swap_aliases_and_recording_keys(self):
        self.assertFalse(self.path.exists())
        self.assertEqual(self.mapping.recording_vk("ctrl"), 17)
        self.mapping.save({"w": "s", "s": "w", "shift": "space", "space": "rctrl", "esc": "f2"})
        loaded = KeyMapping(self.path)
        self.assertEqual(loaded.resolve("W"), "s")
        self.assertEqual(loaded.resolve("s"), "w")
        self.assertEqual(loaded.resolve("LShift"), "space")
        self.assertEqual(loaded.resolve("shift_r"), "rshift")
        self.assertEqual(loaded.resolve("escape"), "f2")
        self.assertEqual(loaded.recording_vk("space"), 163)
        self.assertEqual(loaded.recording_vk("w"), ord("S"))
        self.assertEqual(loaded.resolve("f"), "f")

    def test_failed_save_keeps_last_mapping_and_file(self):
        self.mapping.save({"f": "g"})
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.mapping.save({})
        self.assertEqual(self.mapping.resolve("f"), "g")
        self.assertEqual(KeyMapping(self.path).resolve("f"), "g")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_bad_file_does_not_break_input(self):
        self.path.parent.mkdir()
        self.path.write_text('{"f": "g", "bad": "a", "a": [], "b": "invalid"}', encoding="utf-8")
        self.assertEqual(KeyMapping(self.path).bindings(), {"f": "g"})
        self.path.write_text("{", encoding="utf-8")
        with self.assertLogs("src.interaction.key_mapping", level="WARNING"):
            self.assertEqual(KeyMapping(self.path).bindings(), {})

    def test_tap_swap_and_long_press_keep_original_target(self):
        device = self.desktop()
        self.mapping.save({"f": "g", "g": "f", "shift": "tab"})
        device.send_key("F", down_time=0)
        device.send_key_down("lshift")
        self.mapping.save({"shift": "enter"})
        device.send_key_up("shift_l")
        device.send_key_up("shift")
        device.send_key("shift", down_time=0)
        g = KeyCode.from_vk(ord("G"))
        self.assertEqual(
            device.keyboard.mock_calls,
            [
                call.press(g),
                call.release(g),
                call.press(Key.tab),
                call.release(Key.tab),
                call.press(Key.enter),
                call.release(Key.enter),
            ],
        )

    def test_shared_target_and_failed_activation_do_not_release_a_held_key(self):
        device = self.desktop()
        self.mapping.save({"esc": "space"})
        device.send_key_down("escape")
        device.send_key_down("space")
        device.send_key_up("esc")
        self.activate.return_value = False
        with self.assertRaises(InputFocusError):
            device.send_key("space", down_time=0)
        device.keyboard.release.assert_not_called()
        device.send_key_up("space")
        device.keyboard.release.assert_called_once_with(Key.space)

    def test_unmapped_printable_keys_keep_layout_and_shared_output_releases_only_once(self):
        device = self.desktop()
        device.send_key("G", down_time=0)
        self.assertEqual(device.keyboard.mock_calls, [call.press("g"), call.release("g")])
        device.keyboard.reset_mock()
        self.mapping.save({"f": "g"})
        device.send_key_down("f")
        device.send_key_down("g")
        device.send_key_up("f")
        device.send_key_up("g")
        g = KeyCode.from_vk(ord("G"))
        self.assertEqual(device.keyboard.mock_calls, [call.press(g), call.press(g), call.release(g)])

    def test_release_can_retry_after_error_and_edit(self):
        device = self.desktop()
        self.mapping.save({"e": "ralt"})
        device.send_key_down("e")
        device.keyboard.release.side_effect = [OSError, None]
        with self.assertRaises(OSError):
            device.send_key_up("e")
        self.mapping.save({})
        device.send_key_up("e")
        self.assertEqual(device.keyboard.release.call_args_list, [call(Key.alt_r), call(Key.alt_r)])

    def test_new_press_recovers_failed_release_before_using_new_mapping(self):
        device = self.desktop()
        self.mapping.save({"e": "ralt"})
        device.send_key_down("e")
        device.keyboard.release.side_effect = [OSError, None]
        with self.assertRaises(OSError):
            device.send_key_up("e")
        self.mapping.save({"e": "space"})
        device.send_key_down("e")
        self.assertEqual(device.keyboard.mock_calls[-2:], [call.release(Key.alt_r), call.press(Key.space)])

    def test_cloud_route_refresh_and_camera_restore_keep_mapped_movement(self):
        session = Mock()
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        self.mapping.save({"w": "i", "i": "j"})
        device.hold_route_key("w", float("inf"))
        self.mapping.save({"w": "o", "i": "j"})
        device.hold_route_key("w", float("inf"))
        with patch.object(cloud_game.time, "sleep"):
            device._recenter_camera()
        device.send_key_up("w")
        device.send_key("w", down_time=0)
        events = [(c.kwargs["type"], c.kwargs["code"]) for c in session.call.call_args_list if c.args == ("key",)]
        self.assertEqual(
            events,
            [
                ("keyDown", "KeyI"),
                ("keyDown", "KeyI"),
                ("keyUp", "KeyI"),
                ("keyDown", "AltLeft"),
                ("keyUp", "AltLeft"),
                ("keyDown", "KeyI"),
                ("keyUp", "KeyI"),
                ("keyDown", "KeyO"),
                ("keyUp", "KeyO"),
            ],
        )
        self.assertFalse(device.keys)

    def test_cloud_retries_failed_release_before_reusing_target_for_another_key(self):
        session = Mock()
        device = cloud_game.CloudInteraction(SimpleNamespace(session=session, connected=lambda: True), None)
        self.mapping.save({"e": "rctrl"})
        device.send_key_down("e")
        session.call.return_value = False
        with self.assertRaises(RuntimeError):
            device.send_key_up("e")
        self.mapping.save({"f": "rctrl"})
        session.call.return_value = True
        device.send_key("f", down_time=0)
        events = [c.kwargs for c in session.call.call_args_list]
        self.assertEqual([e["type"] for e in events], ["keyDown", "keyUp", "keyUp", "keyDown", "keyUp"])
        self.assertTrue(all(e["code"] == "ControlRight" for e in events))
        self.assertEqual([e["modifiers"] for e in events], [2, 0, 0, 2, 0])


class TestMouseSideButtons(MappingTest):
    def test_side_button_target_persists_and_records_xbutton(self):
        self.mapping.save({"t": "mouse4"})
        loaded = KeyMapping(self.path)
        self.assertEqual(loaded.resolve("T"), "mouse4")
        self.assertEqual(loaded.recording_vk("t"), 5)
        self.assertEqual(loaded.recording_vk("mouse5"), 6)
        with self.assertRaises(ValueError):
            loaded.save({"mouse4": "t"})

    def test_mapped_side_button_uses_mouse_controller(self):
        device = self.desktop()
        self.mapping.save({"t": "mouse5"})
        with (
            patch.object(game_interaction.win32gui, "WindowFromPoint", return_value=42),
            patch.object(game_interaction.win32api, "GetCursorPos", return_value=(7, 9)),
        ):
            device.send_key_down("t")
            device.send_key_up("t")
        device.mouse.press.assert_called_once_with(Button.x2)
        device.keyboard.press.assert_not_called()
        device.mouse.release.assert_called_once_with(Button.x2)

    def test_side_button_moves_pointer_into_game_window_and_restores(self):
        device = self.desktop()
        self.mapping.save({"t": "mouse4"})
        with (
            patch.object(game_interaction.win32gui, "WindowFromPoint", return_value=1),
            patch.object(game_interaction.win32gui, "GetClientRect", return_value=(0, 0, 200, 100)),
            patch.object(game_interaction.win32gui, "ClientToScreen", return_value=(100, 50)),
            patch.object(game_interaction.win32api, "GetCursorPos", return_value=(7, 9)),
            patch.object(game_interaction.win32api, "SetCursorPos") as set_pos,
            patch.object(game_interaction, "require_pointer_target"),
        ):
            device.send_key_down("t")
            device.send_key_up("t")
        # 按下与释放前都确认指针位置，最后一次释放后还原最初位置。
        self.assertEqual(set_pos.call_args_list, [call((100, 50)), call((100, 50)), call((7, 9))])

    def test_side_button_is_not_pressed_when_target_is_occluded(self):
        device = self.desktop()
        self.mapping.save({"t": "mouse4"})
        with (
            patch.object(game_interaction.win32gui, "WindowFromPoint", return_value=1),
            patch.object(game_interaction.win32gui, "GetClientRect", return_value=(0, 0, 200, 100)),
            patch.object(game_interaction.win32gui, "ClientToScreen", return_value=(100, 50)),
            patch.object(game_interaction.win32api, "GetCursorPos", return_value=(7, 9)),
            patch.object(game_interaction.win32api, "SetCursorPos"),
            patch.object(
                game_interaction, "require_pointer_target", side_effect=game_interaction.InputFocusError("遮挡")
            ),
            self.assertRaises(game_interaction.InputFocusError),
        ):
            device.send_key_down("t")
        device.mouse.press.assert_not_called()
        self.assertNotIn("t", device._pressed_keys)

    def test_second_side_button_does_not_restore_the_first_hold_position(self):
        device = self.desktop()
        self.mapping.save({"t": "mouse4", "f": "mouse5"})
        with (
            patch.object(game_interaction.win32gui, "WindowFromPoint", return_value=1),
            patch.object(game_interaction.win32gui, "GetClientRect", return_value=(0, 0, 200, 100)),
            patch.object(game_interaction.win32gui, "ClientToScreen", return_value=(100, 50)),
            patch.object(game_interaction.win32api, "GetCursorPos", return_value=(7, 9)),
            patch.object(game_interaction.win32api, "SetCursorPos") as set_pos,
            patch.object(game_interaction, "require_pointer_target"),
        ):
            device.send_key_down("t")
            device.send_key_down("f")
            # 第二个键只把指针移回游戏，不应还原到最初的窗口外位置。
            self.assertEqual([c.args[0] for c in set_pos.call_args_list], [(100, 50), (100, 50)])
            device.send_key_up("t")
            self.assertEqual(device._restore_position, (7, 9))
            device.send_key_up("f")
        self.assertEqual(set_pos.call_args_list[-1], call((7, 9)))

    def test_side_button_keeps_pointer_when_already_over_game(self):
        device = self.desktop()
        self.mapping.save({"t": "mouse4"})
        with (
            patch.object(game_interaction.win32gui, "WindowFromPoint", return_value=42),
            patch.object(game_interaction.win32api, "GetCursorPos", return_value=(7, 9)),
            patch.object(game_interaction.win32api, "SetCursorPos") as set_pos,
        ):
            device.send_key_down("t")
            device.send_key_up("t")
        set_pos.assert_not_called()

    def test_unmapped_key_still_uses_keyboard(self):
        device = self.desktop()
        device.send_key("t", down_time=0)
        device.keyboard.press.assert_called_once()
        device.mouse.press.assert_not_called()


class TestKeyMappingSettings(MappingTest):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=str)))
        self.enterContext(patch.object(og, "executor", None))
        install_key_mapping_settings_patch()
        install_key_mapping_settings_patch()
        self.page = SettingsPage()
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.close)
        self.page.resize(950, 640)
        self.page.show()
        self.page.activateWindow()
        self.app.processEvents()
        anchors = [a for a in self.page.anchors if isinstance(a.target, ui.KeyMappingSettings)]
        self.assertEqual(len(anchors), 1)
        anchors[0].click()
        self.section = anchors[0].target

    def press(self, key, *, repeat=False):
        target = QApplication.focusWidget()
        self.assertIsInstance(target, ui.KeyButton)
        assert target is not None
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            event = QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, "", repeat)
            self.app.sendEvent(target, event)
        self.app.processEvents()

    def test_add_by_keyboard_edit_both_sides_and_delete(self):
        self.section.add_button.click()
        self.app.processEvents()
        self.press(Qt.Key.Key_Tab)
        self.press(Qt.Key.Key_Tab, repeat=True)
        self.assertFalse(self.path.exists())
        self.press(Qt.Key.Key_Escape)
        self.assertEqual(KeyMapping(self.path).bindings(), {"tab": "esc"})
        left, right = self.section.findChildren(ui.KeyButton)
        left.click()
        self.press(Qt.Key.Key_F)
        right.click()
        self.press(Qt.Key.Key_Space)
        self.assertEqual(KeyMapping(self.path).bindings(), {"f": "space"})
        self.section.grid.itemAtPosition(1, 3).widget().click()
        self.assertEqual(KeyMapping(self.path).bindings(), {})

    def test_duplicate_same_key_and_focus_loss_do_not_replace_a_binding(self):
        self.section.add_button.click()
        self.app.processEvents()
        self.press(Qt.Key.Key_F)
        self.press(Qt.Key.Key_G)
        self.section.add_button.click()
        self.app.processEvents()
        self.press(Qt.Key.Key_F)
        self.assertTrue(self.section.error.isVisible())
        self.press(Qt.Key.Key_F2)
        self.press(Qt.Key.Key_F2)
        self.assertTrue(self.section.error.isVisible())
        current = QApplication.focusWidget()
        assert isinstance(current, ui.KeyButton)
        self.section.grid.itemAtPosition(2, 3).widget().setFocus()
        self.assertFalse(current.listening)
        self.assertEqual(self.mapping.bindings(), {"f": "g"})

    def test_native_keys_distinguish_sides_keypad_and_punctuation(self):
        for vk, scan, expected in [
            (16, 0x36, "rshift"),
            (17, 0x1D, "ctrl"),
            (17, 0x11D, "rctrl"),
            (0x61, 0, "num1"),
            (0x31, 0, "1"),
            (0xBA, 0, ";"),
            (0, 0, None),
        ]:
            with self.subTest(vk=vk, scan=scan):
                event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_unknown, Qt.KeyboardModifier.NoModifier, scan, vk, 0)
                self.assertEqual(ui.captured_key(event), expected)

    def mouse_press(self, button):
        target = QApplication.focusWidget()
        self.assertIsInstance(target, ui.KeyButton)
        assert target is not None
        event = QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(1, 1), QPointF(1, 1), button, button, Qt.KeyboardModifier.NoModifier
        )
        self.app.sendEvent(target, event)
        self.app.processEvents()

    def test_side_button_records_only_as_target(self):
        self.section.add_button.click()
        self.app.processEvents()
        self.mouse_press(Qt.MouseButton.XButton1)
        self.assertTrue(self.section.error.isVisible())
        self.assertFalse(self.path.exists())
        self.press(Qt.Key.Key_T)
        self.mouse_press(Qt.MouseButton.XButton1)
        self.assertEqual(KeyMapping(self.path).bindings(), {"t": "mouse4"})
        _, right = self.section.findChildren(ui.KeyButton)
        self.assertEqual(right.text(), "Mouse 4")

    def test_side_button_capture_does_not_depend_on_pointer_position(self):
        self.section.add_button.click()
        self.app.processEvents()
        self.press(Qt.Key.Key_T)
        listening = QApplication.focusWidget()
        self.assertIsInstance(listening, ui.KeyButton)
        # 指针不在按钮上：事件发给父控件，仍应转发给正在录入的按钮。
        event = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(1, 1),
            QPointF(1, 1),
            Qt.MouseButton.XButton2,
            Qt.MouseButton.XButton2,
            Qt.KeyboardModifier.NoModifier,
        )
        self.app.sendEvent(self.section, event)
        self.app.processEvents()
        self.assertEqual(KeyMapping(self.path).bindings(), {"t": "mouse5"})

    def test_every_recordable_key_can_be_sent_with_the_same_virtual_key(self):
        for name, (_, _, vk) in KEYS.items():
            with self.subTest(name=name):
                native = SIDE_VKS.get(name, vk)
                event = QKeyEvent(
                    QEvent.Type.KeyPress, Qt.Key.Key_unknown, Qt.KeyboardModifier.NoModifier, 0, native, 0
                )
                self.assertEqual(ui.captured_key(event), name)
                output = game_interaction.keyboard_key(name)
                code = output.value if isinstance(output, Key) else output
                self.assertEqual(code.vk, native)
