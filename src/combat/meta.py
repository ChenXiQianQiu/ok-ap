"""内置战斗方案。自定义时将本文件复制到 user_data/combat/<方案目录>/meta.py。

修改名称、调度器和所需角色。None 表示该项不限角色。

例如先导入 from src.char.starborn import Starborn，再把 chars 改为 (Starborn, None, None)。
可以用相对导入加载同目录下的自定义实现，例如 from .rotation import MyScheduler。
"""

from src.combat.default_scheduler import DefaultScheduler

META = {
    "name": "默认战斗方案",
    "scheduler": DefaultScheduler,
    "chars": (None, None, None),
}
