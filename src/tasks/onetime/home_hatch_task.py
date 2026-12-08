"""逐行检查家园孵化柱并领取已孵化的奇波。"""

from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_home, page_home_building, page_main
from src.icons import Icons
from src.image.stability import hamming_distance, perceptual_hash


class HomeHatchTask(BaseGameTask):
    MAX_SCROLLS = 10
    MAX_CLAIMS = 4
    MAX_STATIONS = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visible = False
        self.name = "自动孵化"
        self.description = "目前仅支持收取"
        self.icon = Icons.Task

    def _claim_station(self) -> None:
        """领取当前孵化柱中已完成的奇波，最多领取四次后返回建筑列表。"""
        claim_area = self.box_of_screen(0.18, 0.49, 0.25, 0.90)
        claimed = 0
        for _ in range(self.MAX_CLAIMS):
            if not self.wait_click_feature(
                FeatureList.home_hatch_collect,
                box=claim_area,
                time_out=2,
                raise_if_not_found=False,
                after_sleep=1,
            ):
                break
            self.logger.info(f"孵化领取：已点击第 {claimed + 1} 次领取，等待结果")
            # 领取点击可能未生效；结果页未出现时重新识别并点击，保证流程稳定。
            self.wait_feature(
                FeatureList.home_hatch_result,
                time_out=10,
                raise_if_not_found=True,
                post_action=lambda: self.wait_click_feature(
                    FeatureList.home_hatch_collect, box=claim_area, time_out=1,
                    raise_if_not_found=False,
                ),
            )
            self.wait_feature(
                FeatureList.tutorial_close,
                box=self.box_of_screen(0.63, 0.79, 0.69, 0.89),
                time_out=10,
                raise_if_not_found=True,
                post_action=self._close_hatch_result,
            )
            claimed += 1
        self.logger.info(f"孵化领取：本柱完成 {claimed} 次领取")
        self.send_key("esc", after_sleep=1)
        self.ui_ensure(page_home_building)

    def _close_hatch_result(self) -> None:
        # 左侧可能被活动入口遮挡。只在结果页点击底部关闭提示，避开放生等操作。
        if self.find_one(FeatureList.home_hatch_result):
            self.click(0.5, 0.93, after_sleep=1)
        else:
            self.sleep(0.1)

    def _process_row(self, top: float, bottom: float) -> int:
        """查找并处理指定纵向区域中一行的孵化柱。

        Args:
            top: 扫描区域上边界占屏幕高度的比例。
            bottom: 扫描区域下边界占屏幕高度的比例。

        Returns:
            int: 区域内识别并处理的孵化柱数量。
        """
        area = self.box_of_screen(0.08, top, 0.80, bottom)
        stations: dict[int, Box] = {}
        # 孵化柱图标会变化，多帧扫描并按列去重，避免漏检或重复处理。
        for frame in self.loop(2, raise_if_time_out=False):
            for station in self.find_feature(FeatureList.home_hatch_station, box=area, frame=frame, threshold=0.8):
                column = int((station.center()[0] - area.x) * 4 / area.width)
                if 0 <= column < 4 and column not in stations:
                    stations[column] = station
            if len(stations) == 4:
                break
        for column, station in sorted(stations.items()):
            self.wait_feature(
                FeatureList.tutorial_close,
                box=self.box_of_screen(0.63, 0.79, 0.69, 0.89),
                time_out=10,
                raise_if_not_found=True,
                pre_action=lambda station=station: self.click_box(station, after_sleep=1),
            )
            self.logger.info(f"孵化领取：扫描区 {top:.2f}–{bottom:.2f} 第 {column + 1} 列发现柱子")
            self._claim_station()
        return len(stations)

    def _scroll_to_next_row_at_end(self) -> bool:
        """向下滚动一行，并判断列表是否已到末尾。

        Returns:
            bool: 滚动前后的列表画面近似不变时返回 True。
        """
        area = self.box_of_screen(0.0880, 0.1213, 0.7995, 0.8694)
        before = perceptual_hash(area.crop_frame(self.next_frame()))
        self.scroll_relative(0.5, 0.5, -9, after_sleep=0.2)
        after = perceptual_hash(area.crop_frame(self.next_frame()))
        return hamming_distance(before, after) <= 3

    def run(self) -> None:
        self.ui_ensure(page_home)
        self.wait_click_feature(FeatureList.home_building_manage, time_out=10, raise_if_not_found=True, after_sleep=1)
        self.ui_ensure(page_home_building)
        matched = 0
        for scroll_index in range(self.MAX_SCROLLS):
            self.logger.info(f"孵化领取：检查第 {scroll_index + 1} 屏")
            matched += self._process_row(0.14, 0.43)
            if matched >= self.MAX_STATIONS:
                break
            if self._scroll_to_next_row_at_end():
                self.logger.info("孵化领取：列表已停止，检查最后两行")
                matched += self._process_row(0.54, 0.78)
                if matched < self.MAX_STATIONS:
                    self._process_row(0.25, 0.49)
                break
        else:
            self.logger.warning(f"孵化领取：达到 {self.MAX_SCROLLS} 次滚动上限")
        self.ui_ensure(page_main)
