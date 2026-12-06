"""小游戏触发任务的公共基类：持有前台输入校验、按键锁与卡帧样本状态。"""

from __future__ import annotations

import threading

import numpy as np
from ok import TriggerTask

from src.core.base_game_task import BaseGameTask


class MinigameTaskBase(BaseGameTask, TriggerTask):
    """各小游戏玩法 Mixin 与 AutoMinigameTask 共享的真实运行时基类。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._active_game: str | None = None
        self._last_game: str | None = None
        self._stalled_frame: tuple[int | None, np.ndarray] | None = None
        self._destroyed: bool = False
        self._key_lock = threading.RLock()

    def _can_input(self, hwnd: int | None) -> bool:
        return (
            not self._destroyed
            and (self._active_game is None or bool(self.config[self._active_game]))
            and self.can_input_in_foreground(hwnd)
        )
