"""Framework entry point shared by all route types."""

from src.core.config_migration import inherit_task_config
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteNavigationError
from src.route.registry import route_labels
from src.route.store import route_store
from src.route.task import BaseRouteTask


class RunRouteTask(BaseRouteTask):
    config_key_migrations = {"刷闪路线": "路线"}
    route_config_key = "路线"

    def load_config(self):
        inherit_task_config(type(self).__name__, "ShinyRouteTask")
        super().load_config()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("运行路线")
        self.description = self.tr("选择已录制的路线，按路线类型执行导航和路径点动作。")
        self.default_config = {self.route_config_key: ""}
        self.config_type = {self.route_config_key: {
            "type": "drop_down", "options": [], "options_provider": self.route_choices, "placeholder": "选择路线",
        }}

    def route_choices(self):
        choices = {}
        for key in route_store.folders():
            try:
                route = route_store.load(key)
                if route.points and route.type_id in route_labels(route):
                    choices[key] = route.name
            except (OSError, ValueError, KeyError, SyntaxError) as exc:
                self.logger.warning(f"Cannot load route {key}: {exc}")
        return choices

    def run(self):
        key = self.config.get(self.route_config_key)
        if not key:
            raise RouteNavigationError(self.tr("请先在路径管理中录制路线，再选择路线。"))
        try:
            self.run_route(route_store.load(key))
        except RoutePause:
            return
