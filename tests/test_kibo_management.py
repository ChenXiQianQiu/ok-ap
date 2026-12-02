import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import og
from ok.ui.qt.kit.buttons import Button
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from src.config import config
from src.core.base_mixin.map_mixin import MapUnavailableError
from src.core.game_window import ManualCaptureError
from src.data.kibo_templates import KiboTemplateStore, match_kibo
from src.gui.kibo_tab import KiboTab
from src.image.kibo_portraits import read_kibo_panel
from src.tasks.onetime.track_kibo_task import TrackKiboTask


def game_frame(name):
    # 实机右侧三分之一。还原客户区坐标以检查脚本实际会点到哪一格。
    path = Path(__file__).parent / "fixtures" / "kibo" / f"{name}.webp"
    panel = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    return cv2.copyMakeBorder(panel, 0, 0, 1280, 0, cv2.BORDER_CONSTANT)


class TestKiboManagement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.top = game_frame("forest_top")
        cls.bottom = game_frame("forest_bottom")
        cls.canyon = game_frame("canyon_top")

    def setUp(self):
        self.store = KiboTemplateStore(Path(self.enterContext(TemporaryDirectory())) / "奇波")

    def test_discovered_tiles_in_reading_order_at_different_scales(self):
        expected = [
            (self.top, [(1589, 469), (1544, 606), (1658, 606), (1771, 606),
                        (1430, 728), (1544, 728), (1658, 728), (1771, 728)]),
            (self.bottom, [(1430, 500), (1544, 500), (1658, 500), (1771, 500),
                           (1544, 623), (1771, 623), (1430, 745), (1544, 745), (1658, 745)]),
            # 此区星结数为 0，仍有三个已经发现、可以追踪的深色真身。
            (self.canyon, [(1589, 469), (1430, 728), (1658, 728)]),
        ]
        for frame, centers in expected:
            for width, height in ((1920, 1080), (1280, 720), (2560, 1440)):
                with self.subTest(size=(width, height), expected=len(centers)):
                    panel = read_kibo_panel(cv2.resize(frame, (width, height)))
                    found = np.array([p.center for p in panel.portraits])
                    np.testing.assert_allclose(found, np.array(centers) * width / 1920, atol=3)
        self.assertFalse(self.store.directory.exists())
        self.assertIsNone(read_kibo_panel(np.zeros_like(self.top)))

    def test_register_recapture_and_rename_are_durable_and_atomic(self):
        tiles = read_kibo_panel(self.top).portraits
        first = self.store.register(tiles[1].image, "  小蓝  ")
        second = self.store.register(tiles[2].image, "大蓝")
        other_size = read_kibo_panel(cv2.resize(self.top, (1280, 720))).portraits
        self.assertEqual(self.store.register(other_size[1].image, "小蓝").uuid, first.uuid)
        fresh = KiboTemplateStore(self.store.directory)
        self.assertEqual({t.name for t in fresh.templates()}, {"小蓝", "大蓝"})
        self.assertEqual(match_kibo(other_size[2].image, fresh.templates()).uuid, second.uuid)
        self.assertIsNone(match_kibo(tiles[3].image, fresh.templates()))
        with patch("src.data.kibo_templates.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            fresh.rename(first.uuid, "新名")
        self.assertCountEqual([f.name for f in fresh.directory.iterdir()], [first.filename, second.filename])
        self.assertEqual(match_kibo(tiles[1].image, fresh.templates()).name, "小蓝")
        fresh.rename(first.uuid, "✨/雪")
        fresh.delete(second.uuid)
        restored, = self.store.templates()
        self.assertEqual((restored.uuid, restored.name), (first.uuid, "✨/雪"))
        np.testing.assert_array_equal(restored.image, first.image)

    def test_undiscovered_tooltip_occludes_only_the_overlapping_portrait(self):
        frame = self.top.copy()
        # 点击左侧剪影时，提示气泡会盖住上方特殊奇波的底座左端。
        cv2.rectangle(frame, (1324, 490), (1531, 553), (255, 255, 255), -1)
        portraits = read_kibo_panel(frame).portraits
        self.assertEqual([p.center for p in portraits], [p.center for p in read_kibo_panel(self.top).portraits[1:]])

    def test_gui_capture_edit_save_library_and_lost_focus(self):
        app = QApplication.instance() or QApplication(["tests", "-platform", "offscreen"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=str)))
        tab = KiboTab(self.store)
        tab.resize(900, 640)
        tab.show()
        self.addCleanup(tab.close)
        device = SimpleNamespace(capture_method=object())
        tab.executor = SimpleNamespace(device_manager=device)
        capture = self.enterContext(patch("src.gui.kibo_tab.capture_manual_frame",
                                          side_effect=[self.top, self.top, ManualCaptureError("失焦")]))

        def take_photo():
            loop = QEventLoop()
            tab.capture_result.finished.connect(loop.quit)
            tab.capture_button.click()
            QTimer.singleShot(4000, loop, loop.quit)
            loop.exec()
            tab.capture_result.finished.disconnect(loop.quit)
            app.processEvents()

        take_photo()
        capture.assert_called_with(device)
        self.assertEqual((len(tab.cards), len(tab.library), tab.columns), (8, 0, 3))
        card = tab.cards[1]
        self.assertEqual(card.label.text(), "未知")
        card.edit_button.click()
        self.assertEqual(card.edit_button.text(), "保存")
        card.editor.setText("  ")
        card.edit_button.click()
        self.assertFalse(self.store.directory.exists())
        card.editor.setText("小蓝")
        card.edit_button.click()
        key, = tab.library
        self.assertEqual((card.label.text(), card.edit_button.text()), ("小蓝", "编辑"))
        # 保存其他模板不能丢掉正在输入的名字。
        other = tab.cards[2]
        other.edit_button.click()
        other.editor.setText("大蓝")
        row = tab.library[key]
        row.edit_button.click()
        row.editor.setText("蓝色奇波")
        row.edit_button.click()
        self.assertEqual(other.editor.text(), "大蓝")
        self.assertEqual(card.label.text(), "蓝色奇波")
        other.edit_button.click()
        take_photo()
        self.assertEqual(tab.cards[1].label.text(), "蓝色奇波")
        self.assertEqual(len(tab.library), 2)
        delete = next(b for b in tab.library[key].findChildren(Button) if b.text() == "删除")
        delete.click()
        self.assertEqual(tab.cards[1].label.text(), "未知")
        take_photo()
        self.assertEqual((tab.cards, tab.message.text()), ([], "失焦"))
        self.assertEqual([t.name for t in self.store.templates()], ["大蓝"])
        self.assertIn(["src.gui.kibo_tab", "KiboTab"], config["custom_tabs"])

    def tracking_task(self):
        task = TrackKiboTask(Mock(), SimpleNamespace(tr=str))
        task.registered_kibos = self.store.templates
        task.click, task.sleep, task.scroll = Mock(), Mock(), Mock()
        return task

    def test_track_by_id_scrolls_and_only_clicks_the_verified_actions(self):
        frog = self.store.register(read_kibo_panel(self.bottom).portraits[-1].image, "雾球蛙")
        for already_tracking in (False, True):
            with self.subTest(already_tracking=already_tracking):
                task = self.tracking_task()
                task.loop = Mock(side_effect=[iter([self.top, self.top, self.bottom, self.bottom]),
                                              iter([self.top]), iter([self.top, self.top])])
                stopped = iter(([True] if already_tracking else [False, True]))
                def map_text(frame, key, region):
                    if key == "stop_tracking":
                        return ["cancel"] if next(stopped) else []
                    return ["track"] if key == "start_tracking" else ["prompt"]
                task._map_text = map_text
                task.ocr = Mock(return_value=["confirm"])
                self.assertEqual(task.track_kibo(frog.uuid).name, "雾球蛙")
                self.assertEqual([c.args[-1] > 0 for c in task.scroll.call_args_list], [True, False])
                clicks = [call(1658, 745, after_sleep=0.25), call("confirm", after_sleep=0.3)]
                if not already_tracking:
                    clicks.append(call("track", after_sleep=0.25))
                self.assertEqual(task.click.call_args_list, clicks)

    def test_absent_wrong_page_and_unexpected_prompt(self):
        task = self.tracking_task()
        with self.assertRaises(MapUnavailableError):
            task.track_kibo("无记录")
        self.store.register(read_kibo_panel(self.bottom).portraits[-1].image, "雾球蛙")
        task.loop = Mock(return_value=iter([self.top] * 4))
        with self.assertRaises(MapUnavailableError):
            task.track_kibo("雾球蛙")
        task.click.assert_not_called()
        task.loop = Mock(return_value=iter([np.zeros_like(self.top)]))
        with self.assertRaises(MapUnavailableError):
            task.track_kibo("雾球蛙")
        task.click.assert_not_called()
        task.loop = Mock(side_effect=[iter([self.bottom, self.bottom]), iter([self.top])])
        task._map_text, task.ocr = Mock(return_value=[]), Mock()
        with self.assertRaises(MapUnavailableError):
            task.track_kibo("雾球蛙")
        task.click.assert_called_once_with(1658, 745, after_sleep=0.25)
        task.ocr.assert_not_called()
