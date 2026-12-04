from ok import Logger, TriggerTask

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.icons import Icons
from src.image.button_detector import ButtonThresholds

logger = Logger.get_logger(__name__)

# 选项整行居中，文案长度会改变复选框的横坐标。两侧留出完整模板和缩放取整的余量。
REMEMBER_BOX = (0.36, 0.497, 0.48, 0.53)
CONFIRM_BOX = (0.5755, 0.5935, 0.5979, 0.6352)
SKIP_PROMPT_BOX = (0.27, 0.443, 0.73, 0.502)

TUTORIAL_CLOSE_BOX = (0.4120, 0.7741, 0.5854, 0.8231)
TUTORIAL_CLOSE_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 200), (180, 25, 255)),
    backdrop_hsv=((84, 40, 34), (96, 68, 52)),
    name="tutorial_close",
    min_backdrop_ratio=0.75,
)


class SkipDialogTask(BaseGameTask, TriggerTask):
    """跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "跳剧情"
        self.description = "跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"
        self.icon = Icons.Trigger

    def _find_tutorial_close(self, frame=None):
        if frame is None:
            frame = getattr(getattr(self, "executor", None), "frame", None)
        if frame is None:
            return None
        return self.find_button(
            self.box_of_screen(*TUTORIAL_CLOSE_BOX),
            frame=frame,
            name="tutorial_close",
            thresholds=TUTORIAL_CLOSE_BUTTON,
        )

    def _skip_popup_target(self, frame):
        """只在同一帧看见已勾选图标和确认按钮时才返回确认按钮。"""
        confirm = self.find_one(FeatureList.confirm_button_2, box=self.box_of_screen(*CONFIRM_BOX), frame=frame)
        if not confirm:
            return None
        checkbox = self.find_one(
            [FeatureList.dialog_remember_uncheck, FeatureList.dialog_remember_check],
            box=self.box_of_screen(*REMEMBER_BOX),
            frame=frame,
        )
        if checkbox and checkbox.name == FeatureList.dialog_remember_check:
            return confirm
        return checkbox

    def _is_open_skip_popup(self, frame):
        # 单独接手已打开的弹窗时，通用的确认按钮和复选框不足以区分其他操作。
        if not self._skip_popup_target(frame):
            return False
        prompts = self.lang.skip_dialog.matchers_for_all_locales("skip_story_prompt")
        return bool(prompts and self.ocr(box=self.box_of_screen(*SKIP_PROMPT_BOX), match=prompts, frame=frame))

    def handle_dialog(self):
        time = self.active_time()
        for frame in self.loop(5, raise_if_time_out=False):
            # 优先处理 Skip
            if skip_dialog := self.find_one(FeatureList.skip_dialog, frame=frame):
                self.click(skip_dialog)
                time = self.active_time()
                continue

            if target := self._skip_popup_target(frame):
                self.click(target)
                self.sleep(0.5)
                time = self.active_time()
                continue

            if confirm := self.find_skip_story_button(frame=frame):
                self.click(confirm)
                time = self.active_time()
                continue

            if self.active_time() - time >= 1:
                break

    def handle_tutorial(self):
        while True:
            clicked = False
            for frame in self.loop(5, raise_if_time_out=False):
                if close_btn := self._find_tutorial_close(frame=frame):
                    self.click(close_btn)
                    clicked = True
                    break

                if feat := self.find_one(FeatureList.tutorial_arrow_right):
                    self.click(feat)
                    clicked = True
                    break

                self.sleep(0.05)

            if not clicked:
                break

    def run(self):
        frame = self.frame
        if self.find_one(FeatureList.skip_dialog, frame=frame) or self._is_open_skip_popup(frame):
            logger.info("检测到跳过对话框，开始处理")
            self.handle_dialog()
            return

        if self.find_one(FeatureList.tutorial_arrow_right) or self._find_tutorial_close():
            logger.info("检测到教程，开始处理")
            self.handle_tutorial()
            return
