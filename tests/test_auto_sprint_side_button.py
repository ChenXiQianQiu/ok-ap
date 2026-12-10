"""自动冲刺映射到鼠标侧键时的发送与配对释放。"""

import unittest
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from pynput.keyboard import Key
from pynput.mouse import Button

from src.tasks.trigger import auto_sprint_task as sprint


class SprintSideButtonTest(unittest.TestCase):
    def sprint_input(self):
        device = object.__new__(sprint._SprintInput)
        device._keyboard = Mock()
        device._mouse = Mock()
        device.task = cast(
            sprint.AutoSprintTask,
            SimpleNamespace(
                executor=SimpleNamespace(interaction=SimpleNamespace(hwnd_window=SimpleNamespace(hwnd=42)))
            ),
        )
        return device

    def hold(self):
        return SimpleNamespace(released=SimpleNamespace(wait=lambda timeout: None))

    def test_side_button_target_uses_mouse_controller(self):
        device = self.sprint_input()
        with (
            patch.object(sprint.win32gui, "WindowFromPoint", return_value=42),
            patch.object(sprint.win32api, "GetCursorPos", return_value=(1, 1)),
        ):
            device._send_once("mouse4", self.hold())
        device._mouse.press.assert_called_once_with(Button.x1)
        device._mouse.release.assert_called_once_with(Button.x1)
        device._keyboard.press.assert_not_called()

    def test_side_button_pulse_is_skipped_when_pointer_is_elsewhere(self):
        device = self.sprint_input()
        with (
            patch.object(sprint.win32gui, "WindowFromPoint", return_value=7),
            patch.object(sprint.win32api, "GetCursorPos", return_value=(1, 1)),
        ):
            device._send_once("mouse4", self.hold())
        device._mouse.press.assert_not_called()

    def test_keyboard_target_keeps_keyboard_controller(self):
        device = self.sprint_input()
        device._send_once("shift", self.hold())
        device._keyboard.press.assert_called_once_with(Key.shift_l)
        device._keyboard.release.assert_called_once_with(Key.shift_l)
        device._mouse.press.assert_not_called()


if __name__ == "__main__":
    unittest.main()
