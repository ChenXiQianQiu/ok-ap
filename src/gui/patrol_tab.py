"""Patrol editor and live monitor. Game operations run on the framework executor."""

from dataclasses import replace
from datetime import datetime, timedelta

from ok import Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.tasks_page import start_pending, stop_task
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from src.core.user_data import REPORTS_DIR
from src.data.game_map import map_catalog
from src.gui.patrol_map import PatrolMap
from src.gui.route_tab import return_to_editor, start_single_route
from src.patrol.store import PatrolPoint, departures, patrol_store
from src.tasks.onetime.run_patrol_task import RunPatrolTask


class PatrolTab(CustomTab):
    name = "巡游管理"
    icon = Icon.GAME
    add_after_default_tabs = False
    captured = Signal(object, object)

    def __init__(self, store=patrol_store):
        super().__init__()
        self.store = store
        self.plan = self.job = None
        self._task = None
        self.vBoxLayout.setSpacing(10)

        def button(row, title, action, *, primary=False):
            control = Button(title, variant="primary") if primary else Button(title)
            control.clicked.connect(action)
            row.addWidget(control)
            return control

        header = QHBoxLayout()
        self.plans = ComboBox()
        self.plans.setAccessibleName(self.tr("巡游路线"))
        self.plans.currentIndexChanged.connect(self._select)
        header.addWidget(self.plans, 1)
        self.new = button(header, self.tr("新建巡游"), self._new)
        self.share = button(header, self.tr("分享"), self._share)
        self.run_button = button(header, self.tr("运行巡游"), self._run, primary=True)
        self.addLayout(header)

        origin = QHBoxLayout()
        self.areas, self.starts = ComboBox(), ComboBox()
        for area in map_catalog().values():
            if departures(area):
                self.areas.addItem(self.tr(area.name), area.id)
        self.areas.currentIndexChanged.connect(self._area)
        self.starts.activated.connect(self._change_start)
        origin.addWidget(Label(self.tr("地图")))
        origin.addWidget(self.areas, 1)
        origin.addWidget(Label(self.tr("起始传送点")))
        origin.addWidget(self.starts, 2)
        self.start_height = QLineEdit()
        self.start_height.setAccessibleName(self.tr("起点升降（米）"))
        self.start_height.setPlaceholderText("meta.py")
        self.start_height.setToolTip(self.tr("留空使用 meta.py 的起点升降，默认上升 12 米。"))
        self.start_height.setClearButtonEnabled(True)
        self.start_height.setMaximumWidth(200)
        self.start_height.editingFinished.connect(self._edit_start_height)
        origin.addWidget(Label(self.tr("起点升降（米）")))
        origin.addWidget(self.start_height)
        self.addLayout(origin)
        self.status = Label("", word_wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.add_widget(self.status)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setStyleSheet("QSplitter::handle { background: transparent; }")
        left = QWidget()
        layout = QVBoxLayout(left)
        layout.setContentsMargins(0, 0, 0, 0)
        self.canvas = PatrolMap()
        self.canvas.add_point.connect(lambda x, z: self._append(PatrolPoint(x, z)))
        self.canvas.select_start.connect(self._pick_start)
        layout.addWidget(self.canvas, 1)
        tools = QHBoxLayout()
        button(tools, "−", lambda: self.canvas.zoom_by(0.8))
        button(tools, "+", lambda: self.canvas.zoom_by(1.25))
        button(tools, self.tr("全图"), lambda: self.canvas.fit(False))
        button(tools, self.tr("查看路线"), lambda: self.canvas.fit())
        tools.addStretch()
        layout.addLayout(tools)
        split.addWidget(left)

        right = QWidget()
        right.setMaximumWidth(370)
        panel = QVBoxLayout(right)
        panel.setContentsMargins(6, 0, 0, 0)
        self.summary = Label("")
        panel.addWidget(self.summary)
        self.points = QListWidget()
        self.points.setAccessibleName(self.tr("途径点"))
        self.points.currentRowChanged.connect(self._point)
        self.canvas.select_point.connect(self.points.setCurrentRow)
        panel.addWidget(self.points, 1)
        reorder = QHBoxLayout()
        self.up = button(reorder, self.tr("上移"), lambda: self._move(-1))
        self.down = button(reorder, self.tr("下移"), lambda: self._move(1))
        self.remove = button(reorder, self.tr("移除"), self._remove)
        panel.addLayout(reorder)
        form = QFormLayout()
        self.coords = []
        for label, limit in (("X", 1e7), ("Z", 1e7), (self.tr("到点升降（米）"), 1000)):
            field = QDoubleSpinBox()
            field.setRange(-limit, limit)
            field.setDecimals(2)
            field.setKeyboardTracking(False)
            field.valueChanged.connect(self._edit)
            self.coords.append(field)
            form.addRow(label, field)
        panel.addLayout(form)
        panel.addWidget(Label(self.tr("正数上升，负数下降。高度按坐骑速度估算，可在 meta.py 校准。"),
                              "secondary", word_wrap=True))
        self.capture = button(panel, self.tr("从游戏添加途径点"), self._capture)
        split.addWidget(right)
        split.setStretchFactor(0, 1)
        split.setSizes([660, 270])
        split.setChildrenCollapsible(False)
        self.add_widget(split, 1)
        self.hint = Label("", "secondary", word_wrap=True)
        self.add_widget(self.hint)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.hide()
        self.add_widget(self.message)
        footer = QHBoxLayout()
        self.open_folder = button(footer, self.tr("打开巡游目录"), self._open_plan)
        self.reports = button(footer, self.tr("巡游报告"), self._reports)
        footer.addStretch()
        self.rename = button(footer, self.tr("重命名"), self._rename)
        self.delete = button(footer, self.tr("删除巡游"), self._delete)
        self.addLayout(footer)
        for combo in (self.plans, self.areas, self.starts):
            combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.captured.connect(self._captured)
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._sync)
        self._area()
        self._buttons()

    @property
    def task(self):
        if self._task is None and self.executor:
            self._task = self.get_task(RunPatrolTask)
        return self._task

    def showEvent(self, event):
        super().showEvent(event)
        self._task = None
        if not self.job:
            self._refresh()
        self._sync()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _busy(self):
        task = self.task
        return bool(task and self.executor and (task.enabled or start_pending(task) or self.executor.current_task is task))

    def _refresh(self, key=None):
        key = key or self.plans.currentData()
        with QSignalBlocker(self.plans):
            self.plans.clear()
            for folder in self.store.folders():
                try:
                    self.plans.addItem(self.store.load(folder).name, folder)
                except (OSError, ValueError) as exc:
                    self.message.setText(str(exc))
            self.plans.setCurrentIndex(max(0, self.plans.findData(key)))
        self._select()

    def _select(self):
        self.plan = self.canvas.progress = None
        key = self.plans.currentData()
        if key:
            try:
                self.plan = self.store.load(key)
            except (OSError, ValueError) as exc:
                self.message.setText(str(exc))
        if self.plan:
            with QSignalBlocker(self.areas):
                self.areas.setCurrentIndex(self.areas.findData(self.plan.area_id))
        self._area()
        self._list(0)
        self.canvas.fit()

    def _area(self):
        area = map_catalog()[self.areas.currentData()]
        self.canvas.set_area(area)
        self.starts.clear()
        for p in departures(area):
            self.starts.addItem(f"{self.tr(p.name)} · {p.id}", p.id)
        if self.plan:
            self.starts.setCurrentIndex(self.starts.findData(self.plan.waypoint_id))

    def _pick_start(self, key):
        self.starts.setCurrentIndex(self.starts.findData(key))

    def _change_start(self):
        if self.plan:
            self._save(self.points.currentRow(), waypoint_id=self.starts.currentData())
            self.canvas.fit()

    def _list(self, index):
        self.canvas.plan = self.plan
        height = self.plan.start_height if self.plan else None
        self.start_height.setText("" if height is None else f"{height:+}")
        points = self.plan.points if self.plan else ()
        self.summary.setText(self.tr("{count} 个途径点 · {distance:.0f} 米").format(
            count=len(points), distance=self.plan.distance if self.plan else 0))
        with QSignalBlocker(self.points):
            self.points.clear()
            for _ in points:
                self.points.addItem("")
            self._label_points(None)
            self.points.setCurrentRow(min(index, len(points)-1))
        self._point(self.points.currentRow())

    def _label_points(self, progress):
        # Outbound and return segments can cover each other on the map.
        if not self.plan:
            return
        for i, point in enumerate(self.plan.points):
            prefix = ""
            if progress:
                prefix = "✓  " if i in progress.completed else "▶  " if i == progress.segment else "·  "
            height = f"  {point.height:+g} m" if point.height else ""
            self.points.item(i).setText(f"{prefix}{i+1}    {point.x:.1f}, {point.z:.1f}{height}")

    def _point(self, index):
        self.canvas.selected = index
        self.canvas.update()
        point = self.plan.points[index] if self.plan and index >= 0 else PatrolPoint(0, 0)
        for field, value in zip(self.coords, (point.x, point.z, point.height), strict=True):
            with QSignalBlocker(field):
                field.setValue(value)
        self._buttons()

    def _buttons(self):
        self.message.setVisible(bool(self.message.text()))
        running = self._busy()
        idle = not running and self.job is None
        edit = idle and self.plan is not None
        index = self.points.currentRow()
        self.plans.setEnabled(idle)
        self.new.setEnabled(idle)
        self.areas.setEnabled(idle and not self.plan)
        self.starts.setEnabled(idle)
        self.canvas.editable = idle
        self.capture.setEnabled(edit and self.task is not None)
        self.start_height.setEnabled(edit)
        self.up.setEnabled(edit and index > 0)
        self.down.setEnabled(bool(edit and 0 <= index < len(self.plan.points)-1))
        self.remove.setEnabled(edit and index >= 0)
        for field in self.coords:
            field.setEnabled(edit and index >= 0)
        self.share.setEnabled(bool(edit and self.plan.points))
        self.rename.setEnabled(edit)
        self.delete.setEnabled(edit)
        self.open_folder.setEnabled(self.plan is not None)
        self.run_button.setText(self.tr("停止巡游") if running else self.tr("运行巡游"))
        self.run_button.setEnabled(bool(running or (edit and self.plan.points and self.task)))

    def _save(self, index, **changes):
        if not self.plan or self._busy() or self.job:
            return
        try:
            self.plan = self.store.update(self.plan, **changes)
            self.canvas.progress = None
            self.message.clear()
            self._list(index)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _append(self, point):
        if self.plan:
            self._save(len(self.plan.points), points=(*self.plan.points, point))

    def _edit_start_height(self):
        if not self.plan:
            return
        text = self.start_height.text().strip()
        try:
            height = float(text.replace(",", ".")) if text else None
            if height is not None and not -1000 <= height <= 1000:
                raise ValueError
        except ValueError:
            self.message.setText(self.tr("起点升降请输入 −1000 到 1000 之间的米数，或留空。"))
            self._list(self.points.currentRow())
            return
        if height != self.plan.start_height:
            self._save(self.points.currentRow(), start_height=height)

    def _move(self, offset):
        if not self.plan:
            return
        i = self.points.currentRow()
        points = list(self.plan.points)
        points.insert(i+offset, points.pop(i))
        self._save(i+offset, points=tuple(points))

    def _remove(self):
        if not self.plan:
            return
        i = self.points.currentRow()
        points = self.plan.points
        self._save(i, points=points[:i] + points[i+1:])

    def _edit(self):
        i = self.points.currentRow()
        if not self.plan or i < 0:
            return
        points = list(self.plan.points)
        changes = {key: field.value() for key, field in zip(("x", "z", "height"), self.coords, strict=True)
                   if field.value() != round(getattr(points[i], key), 2)}
        if changes:
            points[i] = replace(points[i], **changes)
            self._save(i, points=tuple(points))

    def _new(self):
        # Always let the user choose the map, including when another patrol is selected.
        dialog = Dialog(self, self.tr("新建巡游"), "", ok_text=self.tr("创建路线"), cancel_text=self.tr("取消"))
        name, areas, starts = QLineEdit(), ComboBox(), ComboBox()
        name.setPlaceholderText(self.tr("路线名称"))
        for i in range(self.areas.count()):
            areas.addItem(self.areas.itemText(i), self.areas.itemData(i))
        areas.setCurrentIndex(self.areas.currentIndex())

        def refresh():
            starts.clear()
            for p in departures(map_catalog()[areas.currentData()]):
                starts.addItem(f"{self.tr(p.name)} · {p.id}", p.id)

        areas.currentIndexChanged.connect(refresh)
        refresh()
        starts.setCurrentIndex(starts.findData(self.starts.currentData()))
        for widget in (name, areas, starts):
            dialog.body.addWidget(widget)
        dialog.ok_button.setEnabled(False)
        name.textChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        QTimer.singleShot(0, name.setFocus)
        try:
            if dialog.exec():
                plan = self.store.create(name.text(), areas.currentData(), starts.currentData())
                self.message.clear()
                self._refresh(plan.directory.name)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
        finally:
            dialog.deleteLater()

    def _rename(self):
        if not self.plan:
            return
        dialog = Dialog(self, self.tr("重命名"), self.tr("路线名称"),
                        ok_text=self.tr("保存"), cancel_text=self.tr("取消"))
        name = QLineEdit(self.plan.name)
        name.selectAll()
        name.textChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        dialog.body.addWidget(name)
        QTimer.singleShot(0, name.setFocus)
        try:
            if dialog.exec() and name.text().strip():
                self._save(self.points.currentRow(), name=name.text().strip())
                if self.plan:
                    self.plans.setItemText(self.plans.currentIndex(), self.plan.name)
        finally:
            dialog.deleteLater()

    def _delete(self):
        if not self.plan:
            return
        dialog = Dialog(self, self.tr("删除巡游"), self.tr("将巡游「{name}」及其配置移到回收站？").format(name=self.plan.name),
                        ok_text=self.tr("删除巡游"), cancel_text=self.tr("取消"), danger=True)
        dialog.message_label.setTextFormat(Qt.TextFormat.PlainText)
        QTimer.singleShot(0, dialog.cancel_button.setFocus)
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        if self._busy():
            return
        try:
            key = self.plan.directory.name
            self.store.delete(self.plan)
            if self.task:
                queue = self.task.config.get(self.task.route_config_key, [])
                if key in queue:
                    self.task.config[self.task.route_config_key] = [item for item in queue if item != key]
            self._refresh()
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))

    def _share(self):
        if not self.plan:
            return
        from src.gui.workshop_tab import share_work

        share_work(self, self.plan.directory, "patrol")

    def _open_plan(self):
        if self.plan:
            self._open(self.plan.directory)

    def _open(self, path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))

    def _reports(self):
        folder = REPORTS_DIR / "patrol"
        if self.canvas.progress and self.canvas.progress.report:
            folder = self.canvas.progress.report
        folder.mkdir(parents=True, exist_ok=True)
        self._open(folder)

    def _available(self):
        executor = self.executor
        if not executor:
            return False
        if executor.current_job or executor.exclusive_owner or executor.current_task in executor.onetime_tasks:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return False
        self.message.clear()
        return True

    def _capture(self):
        if not self.executor or not self.plan or not self._available():
            return
        task, area_id = self.task, self.plan.area_id
        try:
            self.message.setText(self.tr("正在读取游戏位置…"))
            self.job = self.executor.submit(lambda: task.capture_point(area_id), name="Patrol editor")
            self.job.future.add_done_callback(self._done)
        except Exception as exc:
            self._captured(None, exc)
        self._buttons()

    def _done(self, future):
        try:
            point = future.result()
        except Exception as exc:
            self.captured.emit(None, exc)
        else:
            self.captured.emit(point, None)

    @Slot(object, object)
    def _captured(self, point, error):
        self.job = None
        if error:
            self.message.setText(self.tr(str(error)))
        else:
            self._append(point)
            self.canvas.fit()
        self._buttons()
        return_to_editor(self)

    def _run(self):
        task = self.task
        if self._busy():
            stop_task(task)
        elif self.plan and self._available():
            task.progress = None
            start_single_route(task, self, self.plan.directory.name)
        self._sync()

    def _sync(self):
        task = self.task
        progress = task.progress if task else None
        if progress and self._busy() and self.plans.currentData() != progress.plan.directory.name:
            self._refresh(progress.plan.directory.name)
        previous = self.canvas.progress
        if (progress and self.plan and progress.plan.directory.name == self.plan.directory.name
                and replace(progress.plan, directory=self.plan.directory) == self.plan):
            if previous is None or (progress.state == "running" and previous.state != "running"):
                self.canvas.request_color()
            self.canvas.progress = progress
            if not previous or previous.segment != progress.segment or previous.completed != progress.completed:
                self._label_points(progress)
            self.hint.setText(self.tr("绿色已完成 · 橙色当前段 · 虚线待巡游 · 蓝点为玩家 · 黄星为小地图定位 · 粉星为视野发现处"))
            states = {"starting": self.tr("正在传送"), "running": self.tr("巡游中"), "completed": self.tr("已完成"),
                      "stopped": self.tr("已停止"), "failed": self.tr("失败")}
            parts = [states[progress.state], f"{len(progress.completed)}/{len(self.plan.points)}"]
            if progress.segment is not None:
                parts.append(self.tr("第 {number} 段").format(number=progress.segment+1))
            if progress.position:
                x, z = progress.position
                parts.append(f"X {x:.1f}  Z {z:.1f}")
            parts.append(f'{self.tr("特殊奇波")} {len(progress.discoveries)}')
            if progress.remaining is not None:
                eta = datetime.now() + timedelta(seconds=progress.remaining)
                parts.append(self.tr("预计完成 {time}").format(time=eta.strftime("%H:%M:%S")))
            if progress.error:
                parts.append(progress.error)
            self.status.setText("   ·   ".join(parts))
            self.status.show()
            self.canvas.update()
        else:
            self.canvas.progress = None
            if previous:
                self._label_points(None)
                self.canvas.update()
            self.status.clear()
            self.status.hide()
            self.hint.setText(self.tr("点击地图追加途径点，拖动平移，滚轮缩放。修改自动保存。") if self.plan else
                              self.tr("选择地图和传送点，再新建巡游。绿色圆点是可选起点。"))
        self._buttons()
