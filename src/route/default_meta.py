"""仅控制本目录的路线。保存后，下次录制、回放或运行时读取。

只需要一种行为时，可以把下面整个 META 换成这一行，按顺序走一遍后停止。
META = {"name": "单次导航", "scheduler": DefaultScheduler}

自定义时，继承 src.route.BaseScheduler 实现 run()，或继承 DefaultScheduler 改写
on_point(index, lap) 和 should_repeat(lap)，然后把 scheduler 换成自己的类。
可以直接在本文件定义调度器，也可以从同目录导入，例如 from .my_scheduler import MyScheduler。
此文件会作为 Python 代码执行，只使用可信代码。
"""

from src.route import DefaultScheduler
from src.route.shiny_scheduler import ShinyScheduler

META = {
    "shiny": {"name": "刷闪", "scheduler": ShinyScheduler},
    # 取消下一行的注释，重新打开路径管理，即可将本路线切换为单次导航。
    # "walk": {"name": "单次导航", "scheduler": DefaultScheduler},
}
