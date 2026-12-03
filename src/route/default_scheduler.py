"""Sequential navigation with optional point actions, retries and repeat policy."""

import math
from enum import Enum, auto

from src.route.base_scheduler import BaseScheduler
from src.route.navigation import RoutePathBlocked


class PointResult(Enum):
    NEXT = auto()
    REJOIN = auto()
    STOP = auto()


class DefaultScheduler(BaseScheduler):
    """Walk once by default. Opt into retries only if earlier actions can safely repeat."""

    retry_blocked = False

    def begin_lap(self, lap: int):
        self.go_to_start()

    def on_point(self, index: int, lap: int) -> PointResult:
        return PointResult.NEXT

    def should_repeat(self, lap: int) -> bool:
        return False

    def run(self):
        lap = 1
        retried = set()
        for _ in self.task.loop(time_out=math.inf, yield_frame=False):
            self.begin_lap(lap)
            action = PointResult.NEXT
            for index in range(len(self.route.points)):
                try:
                    self.go_to_point(index, rejoin=action is PointResult.REJOIN)
                except RoutePathBlocked as exc:
                    if not self.retry_blocked or index in retried or not self.task._can_drive():
                        raise
                    self.task.logger.warning(f"Restarting route after blocked movement on segment {index + 1}: {exc}")
                    retried.add(index)
                    break
                action = self.on_point(index, lap)
                if action is PointResult.STOP:
                    return
            else:
                if not self.should_repeat(lap):
                    return
                lap += 1
                retried.clear()
