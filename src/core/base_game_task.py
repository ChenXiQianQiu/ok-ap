from collections.abc import Mapping
from contextlib import suppress

from ok import TaskDisabledException

from src.core.base_mixin.map_mixin import MapMixin
from src.core.config_migration import migrate_config_file_keys, migrate_config_values, migrate_trigger_task_config
from src.data.feature_list import FeatureList
from src.data.page import PageNotFoundError, page_main
from src.image.button_detector import ButtonThresholds
from src.image.frame_processes import make_hsv_isolator
from src.image.hsv_config import HSVRange

# 剧情梗概页右侧「跳过剧情 / ストーリーをスキップ」完整按钮区域（1920x1080: 1083,770 -> 1513,826）。
# 传入完整按钮框并放宽 center_x_range，避免日文等较长文本超出中央窗口而被判 text_not_centered；
# 同时开启深灰底色校验，防止放宽横向窗口后在非按钮区域误报。
SKIP_STORY_BOX = (0.564, 0.713, 0.788, 0.765)
SKIP_STORY_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 170), (180, 100, 255)),
    backdrop_hsv=((0, 0, 30), (180, 80, 110)),
    name="skip_story",
    center_x_range=(0.15, 0.85),
    min_backdrop_ratio=0.70,
)


class BaseGameTask(MapMixin):
    """游戏自动化任务基类，提供通用的交互和识别功能。

    新项目从本类派生一次性任务；触发式任务继承
    ``BaseGameTask, TriggerTask``。
    """

    previous_trigger_config: str | None = None

    @property
    def safe_box(self):
        return self.box_of_screen(0.4786, 0.8722, 0.5245, 0.9120)

    @property
    def runtime_locale(self) -> str | None:
        """统一获取运行时 UI 语言。"""
        executor = getattr(self, "executor", None)
        locale_obj = getattr(executor, "locale", None)
        if locale_obj is None:
            return None
        if hasattr(locale_obj, "name"):
            try:
                name_attr = locale_obj.name
                value = name_attr() if callable(name_attr) else name_attr
                if value:
                    return str(value)
            except Exception:
                pass
        return str(locale_obj)

    # ── 配置键迁移 ──────────────────────────────────────
    def load_config(self):
        """走 MRO 收集各 mixin/任务的迁移表，执行键名复制与值转换迁移，再加载配置。

        先做纯键名复制（config_key_migrations），再做值转换（config_value_migrations），
        确保旧格式值（如布尔开关）在复制后仍能被正确转换为新格式（如列表）。
        """
        if self.previous_trigger_config:
            migrate_trigger_task_config(type(self).__name__, self.previous_trigger_config)
        key_migrations = {}
        value_migrations = {}
        for klass in type(self).__mro__:
            table = getattr(klass, 'config_key_migrations', None)
            if table:
                key_migrations.update(table)
            vtable = getattr(klass, 'config_value_migrations', None)
            if vtable:
                value_migrations.update(vtable)
        migrate_config_file_keys(self.__class__.__name__, key_migrations)
        migrate_config_values(self.__class__.__name__, value_migrations)
        super().load_config()

    def handle_task_exception(self, e: Exception, prefix: str):
        """统一处理任务 run() 中的异常逻辑。

        - 截图（前缀基于日期 + prefix）
        - 根据配置 `发生异常时终止游戏` 决定是继续（记录日志）还是终止（记录并不抛出）
        - 对于 `TaskDisabledException` 总是重新抛出以便上层处理
        """
        with suppress(Exception):
            self.screenshot(prefix)

        if not self.config.get("发生异常时终止游戏", False):
            self.log_info("发生异常，继续游戏", notify=True)
            raise e
        else:
            if isinstance(e, TaskDisabledException):
                self.log_info("发生异常，继续游戏", notify=True)
                raise e
            else:
                self.log_info("发生异常，终止游戏", notify=True)

    def mark_task_failure(self, message: str, task_name: str | None = None):
        """统一标记任务失败消息，并截图（包含时间和任务名称）。"""
        name = task_name or getattr(self, "current_task", None) or "UnknownTask"
        with suppress(Exception):
            self.screenshot(f"fail_{name}")
        self.log_info(str(message))

    def _ensure_main(self, esc, time_out=30.0):
        """单次尝试确保回到主界面。

        若已处于主界面或成功通过拓扑导航到达主界面，置 `_logged_in = True` 并返回 True。
        若处于未识别页面（PageNotFoundError），则依次尝试登录弹窗、确认弹窗或按返回键恢复，并返回 False。
        若在已知页面间拓扑导航超时（WaitFailedException），按预期不予捕获，直接向外抛出。
        """
        try:
            if not self.ui_ensure(page_main, time_out=time_out):
                raise TaskDisabledException()
            self._logged_in = True
            return True
        except PageNotFoundError:
            if self.handle_login() or self.handle_confirm() or self.handle_claim_popup():
                self.sleep(self.once_sleep_time)
            elif esc:
                self.back()
                self.sleep(self.once_sleep_time)
            return False

    def ensure_main(self, esc=True, time_out=90, after_sleep=0):
        """
        确保回到主界面（游戏世界）。

        采用基于 UI 拓扑图导航与兜底恢复机制回到主界面：
        1. 将剩余活跃时间传给 `ui_ensure(page_main)`，登录加载和弹窗重试共用总超时；
        2. 若处于未识别页面（捕获 `PageNotFoundError`），依次尝试处理登录弹窗（`handle_login`）、
           确认弹窗（`handle_confirm`）或发送返回键（`back`）；
        3. 在总超时时间（`time_out`）内循环重试。若在已知页面间拓扑导航超时，
           按设计直接向外抛出 `WaitFailedException`，由调用方处理或中断任务。

        Args:
            esc: 是否在未识别页面且无弹窗时执行返回键处理。
            time_out: 等待主界面的总超时时间（秒）。
            after_sleep: 成功回到主界面后额外等待时间（秒）。

        Returns:
            None

        Raises:
            RuntimeError: 当总超时仍未回到主界面时抛出。
            WaitFailedException: 当已知页面间的拓扑导航超时未到达目标时直接向外抛出。
        """
        self.check_resolution()
        self.info_set("current task", self.tr("wait main esc={esc}").format(esc=esc))
        deadline = self.active_time() + time_out
        for _ in self.loop(time_out, yield_frame=False, raise_if_time_out=False):
            remaining = deadline - self.active_time()
            if remaining <= 0:
                break
            if self._ensure_main(esc, time_out=remaining):
                if after_sleep > 0:
                    self.sleep(after_sleep)
                self.info_set("current task", self.tr("in main esc={esc}").format(esc=esc))
                return
        raise RuntimeError('Failed to ensure main.')

    def handle_login(self):
        """
        处理登录界面的各种弹窗（月卡、签到、奖励等）。
        """
        if not self._logged_in and self.find_one(
            feature=[FeatureList.login_out],
            mask_function=make_hsv_isolator(HSVRange.WHITE),
            box=self.box_of_screen(0.92, 0.65, 0.99, 0.99),
        ):
            self.click(0.5, 0.5)
            return True
        return False

    def handle_confirm(self):
        """处理游戏内的特定确认弹窗（如断线重连、系统提示等）。"""
        if result := (
            self.find_one(feature=[
                FeatureList.confirm_button,
                FeatureList.confirm_button_2,
                FeatureList.confirm_button_3,
            ], vertical_variance=0.01, horizontal_variance=0.02)
        ):
            self.log_info("检测到特定弹窗，尝试点击确认")
            self.click(result)
            return True
        return False

    def handle_claim_popup(self) -> bool:
        """识别领奖标题下方的三枚菱形，点击底部空白处关闭弹窗。"""
        if not self.find_one(FeatureList.claim_popup, threshold=0.97):
            return False
        self.click(self.safe_box)
        return True

    def register_config_groups(self, groups: Mapping[str, list[str]], dropdown_name: str = "配置选择"):
        """注册配置分组，支持下拉切换 + 子配置折叠显示"""
        if not hasattr(self, "default_config") or self.default_config is None:
            self.default_config = {}

        if not hasattr(self, "config_type") or self.config_type is None:
            self.config_type = {}

        # 1. 创建下拉选择框
        dropdown_key = dropdown_name
        group_names = list(groups.keys())

        if not group_names:
            print("警告: groups 为空")
            return

        # 注册下拉框配置类型
        self.config_type[dropdown_key] = {
            "type": "drop_down",
            "options": group_names,
            "sub_configs": groups,  # 关键：用于框架实现折叠逻辑
        }

        # 2. 设置默认选中第一个分组
        self.default_config[dropdown_key] = group_names[0]

        # 3. 为所有配置项补充默认值（安全处理）
        for group_items in groups.values():
            for item in group_items:
                key = item if isinstance(item, str) else str(item)

                if key not in self.default_config:
                    if hasattr(self, "config") and self.config is not None and key in self.config:
                        self.default_config[key] = self.config[key]
                    else:
                        self.default_config[key] = None

        self.config_description.update({
            dropdown_key: "配置默认隐藏，选择后展开对应配置项。"
        })

    def find_skip_story_button(self, frame=None):
        """查找剧情梗概页面的跳过剧情按钮，兼容多语言不同长度文本。"""
        return self.find_button(
            self.box_of_screen(*SKIP_STORY_BOX),
            frame=frame,
            name="skip_story",
            thresholds=SKIP_STORY_BUTTON,
        )

    def find_confirm(self):
        """查找对话框中的确认按钮，返回匹配的特征或 None。"""
        frame = self.next_frame()
        return self.find_skip_story_button(frame=frame) or self.find_one(
            feature=[FeatureList.confirm_button, FeatureList.confirm_button_2],
            vertical_variance=0.01,
            horizontal_variance=0.02,
            frame=frame
        ) or self.find_one(
            feature=[FeatureList.confirm_button_2],
            box=self.box_of_screen(0.5755, 0.5935, 0.5979, 0.6352),
            frame=frame
        )
