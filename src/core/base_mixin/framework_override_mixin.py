"""覆写框架方法的底层任务基类：在 BaseTask 上叠加暂停感知计时、分辨率映射与账号后缀。"""

from __future__ import annotations

import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from typing import Literal, overload

import cv2
import numpy as np
from ok import BaseTask, TriggerTask, WaitFailedException

from src.config import config as app_config
from src.core.game_window import find_game_hwnd
from src.core.task_config import (
    ConfigTypeSpec,
    TaskConfigValue,
    config_bool,
    config_float,
    config_int,
    config_string_list,
)
from src.data.feature_list import FeatureList
from src.data.lang import LangAccessor, get_lang_accessor
from src.interaction.mouse import run_at_window_pos
from src.interaction.screen_position import ScreenPosition

feature_values = [f.value for f in FeatureList]


def _round_ratio(value):
    try:
        return round(float(value), 3)
    except Exception:
        return value


class FrameworkOverrideMixin(BaseTask):
    """覆写 BaseTask 核心方法，并提供暂停感知计时、配置读取与分辨率映射。"""

    config: dict[str, TaskConfigValue]
    default_config: dict[str, TaskConfigValue]
    config_type: dict[str, ConfigTypeSpec]
    default_config_group: dict[str, list[str]]
    current_user: str
    support_multi_account: bool
    box: ScreenPosition
    lang: LangAccessor

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_user = ""  # 记录当前用户
        self.support_multi_account = False  # 是否支持多账号执行逻辑
        self.default_config_group = {}  # 配置项分组信息，格式为 { "分组名称": ["配置项1", "配置项2"] }
        self.box = ScreenPosition(self)  # 屏幕位置辅助对象，提供top/bottom/left/right等边界

        # 语言访问器（按模块化 JSON 加载）
        try:
            self.lang = get_lang_accessor(self)
        except Exception:
            self.lang = get_lang_accessor(None)

        self._task_pause_started_at: float | None = None
        self._active_time_paused_total: float = 0.0
        self._seen_executor_pause_start: float | None = getattr(self.executor, "pause_start", None)
        self._logged_in: bool = False
        self._sleep_checks: tuple[Callable[[], None], ...] = ()
        self._feature_cache: dict[tuple[str, int], str] = {}

    # ── 暂停感知的活动计时 ─────────────────────────────

    def active_time(self) -> float:
        """Return monotonic task time with framework pauses excluded."""
        now = time.monotonic()
        executor = self.executor
        executor_pause_start = getattr(executor, "pause_start", None)
        current_executor_pause = 0.0

        if executor_pause_start is not None and executor_pause_start != self._seen_executor_pause_start:
            pause_duration = max(0.0, time.time() - executor_pause_start)
            if executor.paused:
                current_executor_pause = pause_duration
            else:
                self._active_time_paused_total += pause_duration
                self._seen_executor_pause_start = executor_pause_start
        elif executor_pause_start is None:
            self._seen_executor_pause_start = None

        current_task_pause = 0.0
        if self._task_pause_started_at is not None:
            current_task_pause = max(0.0, now - self._task_pause_started_at)

        return now - self._active_time_paused_total - current_executor_pause - current_task_pause

    def sleep(self, timeout):
        """Sleep for active task time, keeping the deadline across pauses."""
        if timeout <= 0:
            return True

        deadline = self.active_time() + timeout
        while True:
            remaining = deadline - self.active_time()
            if remaining <= 0:
                return True
            super().sleep(min(remaining, 0.1))

    @contextmanager
    def use_sleep_check(self, check: Callable[[], None], interval: float) -> Generator[None, None, None]:
        """在一段任务流程内接入框架的睡眠检查，退出时恢复宿主原有检查。"""
        if interval < 0:
            yield
            return
        previous_checks = self._sleep_checks
        previous_interval = self.sleep_check_interval
        if check not in previous_checks:
            self._sleep_checks = (*previous_checks, check)
        self.sleep_check_interval = min(previous_interval, interval) if previous_interval >= 0 else interval
        try:
            yield
        finally:
            self._sleep_checks = previous_checks
            self.sleep_check_interval = previous_interval

    def sleep_check(self):
        super().sleep_check()
        for check in self._sleep_checks:
            check()

    def pause(self):
        if not isinstance(self, TriggerTask) and self._task_pause_started_at is None:
            self._task_pause_started_at = time.monotonic()
        return super().pause()

    def unpause(self):
        if self._task_pause_started_at is not None:
            self._active_time_paused_total += max(0.0, time.monotonic() - self._task_pause_started_at)
            self._task_pause_started_at = None
        return super().unpause()

    def wait_until(
        self,
        condition,
        time_out=0,
        pre_action=None,
        post_action=None,
        settle_time=-1,
        raise_if_not_found=False,
    ):
        """Framework wait_until variant whose timeout freezes while paused."""
        self.executor.reset_scene()
        start = self.active_time()
        if time_out == 0:
            time_out = self.executor.wait_scene_timeout
        settled = None

        while not self.executor.exit_event.is_set():
            if pre_action is not None:
                pre_action()
            self.next_frame()
            result = condition()
            if result:
                if settle_time == -1:
                    settle_time = self.executor.wait_until_settle_time
                if settle_time <= 0:
                    return result
                now = self.active_time()
                if settled is None:
                    settled = now
                elif now - settled > settle_time:
                    return result
                continue

            settled = None
            if post_action is not None:
                post_action()
            if self.active_time() - start > time_out:
                break

        if raise_if_not_found:
            raise WaitFailedException()
        return None

    @overload
    def loop(
        self,
        time_out: float,
        yield_frame: Literal[False],
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[None, None, None]: ...

    @overload
    def loop(
        self,
        time_out: float = 10.0,
        *,
        yield_frame: Literal[False],
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[None, None, None]: ...

    @overload
    def loop(
        self,
        time_out: float = 10.0,
        yield_frame: bool = True,
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[np.ndarray | None, None, None]: ...

    def loop(
        self,
        time_out: float = 10.0,
        yield_frame: bool = True,
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ) -> Generator[np.ndarray | None, None, None]:
        """在超时时间内循环，每次迭代获取新帧并检查超时。

        基于 self.active_time() 计算活跃时长（自动排除任务暂停时间）。

        Args:
            time_out: 最大循环时间（秒），默认 10 秒。
            yield_frame: 是否在每次迭代时获取并产出下一帧（self.next_frame()）。
                为 False 时产出 None。
            raise_if_time_out: 超时未退出时的行为：
                - True（默认）：抛出 TimeoutError('Loop time out.')；
                - False / None：正常退出循环（不抛出异常）；
                - Exception 实例：直接 raise 该异常实例；
                - Exception 子类：raise 该异常类('Loop time out.')。

        Yields:
            np.ndarray | None: 取帧超时或关闭自动取帧时产出 None，调用方按业务处理。

        Raises:
            TimeoutError: 当 raise_if_time_out 为 True 且循环超时未中断时抛出。
            Exception: 当 raise_if_time_out 传入自定义异常且循环超时未中断时抛出。
        """
        start_time = self.active_time()
        while self.active_time() - start_time < time_out:
            if yield_frame:
                yield self.next_frame()
            else:
                yield None
        if raise_if_time_out:
            if isinstance(raise_if_time_out, Exception):
                raise raise_if_time_out
            if isinstance(raise_if_time_out, type) and issubclass(raise_if_time_out, Exception):
                raise raise_if_time_out("Loop time out.")
            raise TimeoutError("Loop time out.")

    # ── 窗口 / 分辨率 / 配置类型安全读取 ───────────────

    def get_game_hwnd(self) -> int:
        """Return the game hwnd resolved from the configured window features."""
        hwnd = find_game_hwnd(app_config.get("windows", {}))
        if hwnd:
            return hwnd
        device_manager = getattr(getattr(self, "executor", None), "device_manager", None)
        hwnd_window = getattr(device_manager, "hwnd_window", None)
        return getattr(hwnd_window, "hwnd", 0)

    def get_feature_by_resolution(self, base_name: str) -> str:
        """根据当前分辨率选择最合适的资源后缀。"""
        cache_key = (base_name, self.width)

        if not hasattr(self, "_feature_cache"):
            self._feature_cache = {}

        if cache_key in self._feature_cache:
            return self._feature_cache[cache_key]

        if self.width >= 3800:
            suffixes = ("_4k", "_2k", "")
        elif self.width >= 2500:
            suffixes = ("_2k", "_4k", "")
        else:
            suffixes = ("", "_2k", "_4k")

        for suffix in suffixes:
            feature_name = base_name + suffix
            if feature_name in feature_values:
                self._feature_cache[cache_key] = feature_name
                return feature_name

        raise AttributeError(f"未找到任何可用资源: {base_name}")

    def get_config_bool(self, key: str, default: bool = False) -> bool:
        """以 bool 类型读取任务配置项。"""
        return config_bool(self.config.get(key, default), default)

    def get_config_int(self, key: str, default: int = 0) -> int:
        """以 int 类型读取任务配置项。"""
        return config_int(self.config.get(key, default), default)

    def get_config_float(self, key: str, default: float = 0.0) -> float:
        """以 float 类型读取任务配置项。"""
        return config_float(self.config.get(key, default), default)

    def get_config_str(self, key: str, default: str = "") -> str:
        """以 str 类型读取任务配置项。"""
        raw = self.config.get(key, default)
        return raw if isinstance(raw, str) else default

    def get_config_list(self, key: str, default: Sequence[str] = ()) -> list[str]:
        """以 list[str] 类型读取任务配置项。"""
        return config_string_list(self.config.get(key), default)

    # ── 坐标 / 点击辅助（把比例坐标四舍五入到 3 位小数） ──

    def box_of_screen(
        self,
        x=0,
        y=0,
        to_x=1.0,
        to_y=1.0,
        width=0.0,
        height=0.0,
        name=None,
        hcenter=False,
        vcenter=False,
        confidence=1.0,
    ):
        return super().box_of_screen(
            _round_ratio(x),
            _round_ratio(y),
            _round_ratio(to_x),
            _round_ratio(to_y),
            width=width,
            height=height,
            name=name,
            hcenter=hcenter,
            vcenter=vcenter,
            confidence=confidence,
        )

    def box_of_screen_scaled(
        self,
        original_screen_width,
        original_screen_height,
        x_original,
        y_original,
        to_x=0,
        to_y=0,
        width_original=0,
        height_original=0,
        name=None,
        hcenter=False,
        vcenter=False,
        confidence=1.0,
    ):
        """Create a screen box scaled from original resolution coordinates with rounded ratios."""
        return super().box_of_screen_scaled(
            original_screen_width,
            original_screen_height,
            _round_ratio(x_original),
            _round_ratio(y_original),
            _round_ratio(to_x),
            _round_ratio(to_y),
            width_original=width_original,
            height_original=height_original,
            name=name,
            hcenter=hcenter,
            vcenter=vcenter,
            confidence=confidence,
        )

    def click_relative(self, x, y, *args, **kwargs):
        return super().click_relative(_round_ratio(x), _round_ratio(y), *args, **kwargs)

    def middle_click_relative(self, x, y, *args, **kwargs):
        """Middle-click at relative screen coordinates with rounded ratios."""
        return super().middle_click_relative(_round_ratio(x), _round_ratio(y), *args, **kwargs)

    # ── 特征识别 / 点击 / 滚轮 / 运行信息覆写 ───────────

    def find_feature(
        self,
        feature_name=None,
        horizontal_variance=0,
        vertical_variance=0,
        threshold=0,
        use_gray_scale=False,
        x=-1,
        y=-1,
        to_x=-1,
        to_y=-1,
        width=-1,
        height=-1,
        box=None,
        canny_lower=0,
        canny_higher=0,
        frame_processor=None,
        template=None,
        match_method=cv2.TM_CCOEFF_NORMED,
        screenshot=False,
        mask_function=None,
        frame=None,
        limit=0,
        target_height=0,
        feature=None,
    ):
        """按当前分辨率映射后执行特征识别。"""
        if feature is not None and feature_name is None:
            feature_name = feature
        if not feature_name:
            raise ValueError("必须提供 feature_name 或 feature 参数")
        if isinstance(feature_name, (list, tuple)):
            feature_name = [self.get_feature_by_resolution(name) for name in feature_name]
        else:
            feature_name = self.get_feature_by_resolution(feature_name)
        return super().find_feature(
            feature_name,
            horizontal_variance,
            vertical_variance,
            threshold,
            use_gray_scale,
            x,
            y,
            to_x,
            to_y,
            width,
            height,
            box,
            canny_lower,
            canny_higher,
            frame_processor,
            template,
            match_method,
            screenshot,
            mask_function,
            frame,
            limit,
            target_height,
        )

    def find_one(
        self,
        feature_name=None,
        horizontal_variance=0,
        vertical_variance=0,
        threshold=0,
        use_gray_scale=False,
        box=None,
        canny_lower=0,
        canny_higher=0,
        frame_processor=None,
        template=None,
        mask_function=None,
        frame=None,
        match_method=cv2.TM_CCOEFF_NORMED,
        screenshot=False,
        limit=1,
        target_height=0,
        feature=None,
    ):
        """按当前分辨率映射后执行单个特征识别。"""
        if feature is not None and feature_name is not None:
            raise ValueError("只能提供 feature 或 feature_name 中的一个参数，不能同时提供两者")
        if feature is None and feature_name is None:
            raise ValueError("必须提供 feature 或 feature_name 中的一个参数")
        if feature is not None and feature_name is None:
            feature_name = feature
        return super().find_one(
            feature_name,
            horizontal_variance,
            vertical_variance,
            threshold,
            use_gray_scale,
            box,
            canny_lower,
            canny_higher,
            frame_processor,
            template,
            mask_function,
            frame,
            match_method,
            screenshot,
            limit,
            target_height,
        )

    def click(self, x=-1, *args, **kwargs):
        """覆写 click，支持直接传入 Hit 对象与 None 空保护。"""
        if "box" in kwargs and hasattr(kwargs["box"], "box"):
            kwargs["box"] = kwargs["box"].box
        if x is None:
            if hasattr(self, "logger") and self.logger:
                self.logger.warning("click: target is None, skip click")
            return False
        if hasattr(x, "box"):
            x = x.box
        elif isinstance(x, list):
            x = [b.box if hasattr(b, "box") else b for b in x]
        return super().click(x, *args, **kwargs)

    def click_box(self, box=None, *args, **kwargs):
        """覆写 click_box，支持直接传入 Hit 对象与 None 空保护。"""
        if box is None:
            if hasattr(self, "logger") and self.logger:
                self.logger.warning("click_box: box is None, skip click")
            return False
        if hasattr(box, "box"):
            box = box.box
        elif isinstance(box, list):
            box = [b.box if hasattr(b, "box") else b for b in box]
        return super().click_box(box, *args, **kwargs)

    def scroll(self, x: int, y: int, count: int) -> None:
        """按屏幕绝对像素坐标滚轮。"""
        run_at_window_pos(self.get_game_hwnd(), super().scroll, x, y, 0.5, x, y, count)

    def scroll_relative(self, x: float, y: float, count: int) -> None:
        """按屏幕相对坐标比例滚轮。"""
        run_at_window_pos(
            self.get_game_hwnd(),
            super().scroll_relative,
            int(x * self.width),
            int(y * self.height),
            0.5,
            x,
            y,
            count,
        )

    def info_set(self, key, value):
        """写入运行时信息，自动追加当前账号后缀。"""
        if self.current_user:
            suffix = self.current_user[-4:] if len(self.current_user) >= 4 else self.current_user
            key = f"{key}({suffix})"
        if value is not None:
            value = str(value).replace("⭐", "")
        return super().info_set(key, value)
