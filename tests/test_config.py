import importlib
import json
import unittest

from src.core.base_game_task import BaseGameTask


class TestTaskConfig(unittest.TestCase):
    def setUp(self):
        self.task = object.__new__(BaseGameTask)
        self.task.config = {}

    def test_boolean_tokens_and_unknown_values(self):
        for value in (True, 1, " On ", "YES", "是", "开启"):
            self.task.config["flag"] = value
            self.assertIs(self.task.get_config_bool("flag", False), True)
        for value in (False, 0, " FALSE ", "0", "no", "关闭"):
            self.task.config["flag"] = value
            self.assertIs(self.task.get_config_bool("flag", True), False)
        self.task.config["flag"] = "unknown"
        self.assertIs(self.task.get_config_bool("flag"), False)
        self.assertIs(self.task.get_config_bool("flag", True), True)

    def test_numeric_conversions_use_defaults_for_invalid_values(self):
        for value in ("", "oops", "NaN", "-inf", "1e999", float("inf"), float("nan"), True, None):
            with self.subTest(value=value):
                self.task.config["value"] = value
                self.assertEqual(self.task.get_config_int("value", 7), 7)
                self.assertEqual(self.task.get_config_float("value", 2.5), 2.5)
        self.task.config.update({"count": " 12 ", "ratio": "0.25", "whole": 4.0, "fraction": 2.8, "huge": 10**400})
        self.assertEqual(self.task.get_config_int("count"), 12)
        self.assertEqual(self.task.get_config_float("ratio"), 0.25)
        self.assertEqual(self.task.get_config_int("whole"), 4)
        self.assertEqual(self.task.get_config_int("fraction", 5), 5)
        self.assertEqual(self.task.get_config_float("huge", 1.5), 1.5)

    def test_string_lists_reject_mixed_items_and_return_independent_copies(self):
        defaults = ["fallback"]
        self.task.config.update({"items": ["a", "a"], "pair": ("a", "b"), "empty": []})
        self.task.config.update(json.loads('{"mixed": ["a", null]}'))
        self.assertEqual(self.task.get_config_list("pair"), ["a", "b"])
        self.assertEqual(self.task.get_config_list("empty", defaults), [])
        self.assertEqual(self.task.get_config_list("mixed", defaults), defaults)
        self.task.get_config_list("missing", defaults).clear()
        self.task.get_config_list("items").clear()
        self.assertEqual(defaults, ["fallback"])
        self.assertEqual(self.task.config["items"], ["a", "a"])


class TestConfig(unittest.TestCase):

    def test_config_registered_tasks_importable(self):
        from src.config import config

        for module_path, class_name in config["onetime_tasks"] + config["trigger_tasks"]:
            with self.subTest(task=class_name):
                module = importlib.import_module(module_path)
                task_class = getattr(module, class_name)
                self.assertTrue(callable(task_class))

    def test_config_required_keys(self):
        from src.config import config

        for key in ("custom_tasks", "config_folder", "onetime_tasks", "trigger_tasks"):
            self.assertIn(key, config)
        from ok.core.ui_config import resolve_ui_config

        self.assertEqual(resolve_ui_config(config)["type"], "qt")

    def test_uid_overlay_registers_optional_framework_setting(self):
        from ok.util.GlobalConfig import create_basic_options

        from src.config import config

        options = create_basic_options(enable_blur=callable(config.get("blur_area")))
        self.assertIs(options.default_config["Enable Blur"], False)
        self.assertIn("Blur Algorithm", options.default_config)
        self.assertIn("Blur Interval", options.default_config)

    def test_uid_overlay_matches_existing_screenshot_mask(self):
        import numpy as np
        from ok.util.blur import get_blur_rects, make_blur_patches

        from src.config import config

        callback = config["blur_area"]
        for w, h, rect in [(1920, 1080, (163, 1057, 135, 23)), (3840, 2160, (326, 2113, 270, 47))]:
            with self.subTest(size=(w, h)):
                self.assertEqual(get_blur_rects(callback, w, h), [rect])
                frame = np.full((h, w, 3), 255, dtype=np.uint8)
                patches = make_blur_patches(frame, callback, "Blur")
                self.assertEqual(patches[0][:4], rect)
                self.assertTrue(np.all(frame == 255))
                x, y, rw, rh = rect
                expected = frame.copy()
                expected[y:y + rh, x:x + rw] = 0
                np.testing.assert_array_equal(config["screenshot_processor"](frame), expected)
        self.assertEqual(callback(0, 1080), [])
        self.assertEqual(callback(1920, 0), [])

    def test_windows_config_includes_cn_and_jp_executables(self):
        from src.config import config

        windows = config["windows"]
        self.assertIn("AzurPromilia.exe", windows["exe"])
        self.assertIn("AzurPromiliaJP.exe", windows["exe"])
        self.assertEqual(windows["hwnd_class"], "UnityWndClass")


if __name__ == "__main__":
    unittest.main()
