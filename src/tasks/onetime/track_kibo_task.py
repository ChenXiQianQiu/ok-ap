from src.core.base_game_task import BaseGameTask


class TrackKiboTask(BaseGameTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "追踪奇波"
        self.description = "在地图探索度页展开「星结奇波」，按注册名追踪当前地区的奇波。"
        self.default_config = {"奇波名": ""}

    def run(self):
        name = self.config.get("奇波名", "").strip()
        if not name:
            raise ValueError(self.tr("请输入奇波名。"))
        item = self.track_kibo(name)
        self.log_info(self.tr("已追踪「{name}」。").format(name=item.name), notify=True)
