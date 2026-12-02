from concurrent.futures import CancelledError

from ok import Icon, TaskDisabledException
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QObject, QSize, Qt, Signal, Slot
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLineEdit, QListWidget

from src.data.game_map import map_catalog
from src.data.kibo_routes import route_store
from src.data.kibo_templates import kibo_store
from src.interaction.mouse import active_and_send_mouse_delta
from src.tasks.onetime.shiny_route_task import RecordingControl, ShinyRouteTask, SpecialKiboFound


class _RouteSignals(QObject):
    progress = Signal(str, str)
    finished = Signal(object, object)


class _NewRouteDialog(Dialog):
    def __init__(self, page, library):
        super().__init__(page, page.tr("新建路线"), page.tr("请先在游戏中站到起始传送点旁。"),
                         ok_text=page.tr("创建路线"), cancel_text=page.tr("取消"))
        self.target = ComboBox()
        self.target.setIconSize(QSize(30, 30))
        self.target.setAccessibleName(page.tr("选择奇波"))
        for item in library:
            image = item.image
            h, w = image.shape[:2]
            portrait = QImage(image.data, w, h, image.strides[0], QImage.Format_BGR888)
            self.target.addItem(QIcon(QPixmap.fromImage(portrait)), item.name, item.uuid)
        self.name_edit = QLineEdit(library[0].name)
        self.name_edit.setAccessibleName(page.tr("路线名称"))
        self.body.addWidget(Label(page.tr("选择奇波")))
        self.body.addWidget(self.target)
        self.body.addWidget(Label(page.tr("路线名称")))
        self.body.addWidget(self.name_edit)
        self.target.currentTextChanged.connect(self._suggest_name)
        self.name_edit.textChanged.connect(lambda text: self.ok_button.setEnabled(bool(text.strip())))
        self.name_edit.returnPressed.connect(self.accept)

    def _suggest_name(self, name):
        if not self.name_edit.isModified():
            self.name_edit.setText(name)

    def validate(self):
        return bool(self.name_edit.text().strip())


class KiboRouteTab(CustomTab):
    name = "刷闪路径管理"
    icon = Icon.GAME
    add_after_default_tabs = False

    def __init__(self, store=route_store, kibos=kibo_store):
        super().__init__()
        self.store = store
        self.kibos = kibos
        self.route = self.job = self.control = None
        self.phase = "idle"
        self.signals = _RouteSignals()
        self.signals.progress.connect(self._progress)
        self.signals.finished.connect(self._finished)
        row = QHBoxLayout()
        row.addWidget(Label(self.tr("刷闪路线"), "subtitle"))
        self.routes = ComboBox()
        self.routes.setAccessibleName(self.tr("刷闪路线"))
        self.routes.currentIndexChanged.connect(self._select)
        row.addWidget(self.routes, 1)
        self.new = Button(self.tr("新建路线"), variant="primary")
        self.new.clicked.connect(self._new)
        row.addWidget(self.new)
        self.delete = Button(self.tr("删除路线"))
        self.delete.clicked.connect(self._delete_route)
        row.addWidget(self.delete)
        self.addLayout(row)
        self.origin = Label("", "secondary", word_wrap=True)
        self.add_widget(self.origin)
        self.segments = QListWidget()
        self.segments.setAccessibleName(self.tr("刷新点"))
        self.segments.currentRowChanged.connect(self._buttons)
        self.add_widget(self.segments)
        line = QHBoxLayout()
        self.append = Button(self.tr("录制下一段"))
        self.redo = Button(self.tr("重录所选段"))
        self.preview = Button(self.tr("回放所选段"))
        self.append.clicked.connect(lambda: self._record(len(self.route.sites)))
        self.redo.clicked.connect(lambda: self._record(self.segments.currentRow()))
        self.preview.clicked.connect(self._preview)
        for button in (self.append, self.redo, self.preview):
            line.addWidget(button)
        line.addStretch()
        self.addLayout(line)
        controls = QHBoxLayout()
        self.start = Button(self.tr("开始录制"), variant="primary")
        self.save = Button(self.tr("结束并保存"), variant="primary")
        self.cancel = Button(self.tr("取消"))
        self.start.clicked.connect(self._start_recording)
        self.save.clicked.connect(self._save_recording)
        self.cancel.clicked.connect(self._cancel)
        for button in (self.start, self.save, self.cancel):
            controls.addWidget(button)
        controls.addStretch()
        self.addLayout(controls)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.PlainText)
        self.add_widget(self.message)
        self.vBoxLayout.addStretch()
        self._buttons()

    def _refresh(self, selected=None, index=None):
        selected = selected or self.routes.currentData()
        self.routes.blockSignals(True)
        try:
            self.routes.clear()
            for key in self.store.folders():
                try:
                    route = self.store.load(key)
                    self.routes.addItem(f"{route.name} · {route.kibo.name}", key)
                except (OSError, ValueError, KeyError) as exc:
                    self.message.setText(str(exc))
            if self.routes.count():
                self.routes.setCurrentIndex(max(0, self.routes.findData(selected)))
        finally:
            self.routes.blockSignals(False)
        self._select()
        if index is not None and 0 <= index < self.segments.count():
            self.segments.setCurrentRow(index)

    def showEvent(self, event):
        super().showEvent(event)
        if self.job is None:
            self._refresh()

    def _select(self):
        self.route = None
        self.segments.clear()
        self.origin.clear()
        key = self.routes.currentData()
        if key:
            try:
                self.route = route = self.store.load(key)
                waypoint = map_catalog()[route.area_id].waypoint(route.waypoint_id)
                self.origin.setText(self.tr("初始传送点 · {name}").format(name=self.tr(waypoint.name)))
                for number, (x, z) in enumerate(route.sites, 1):
                    self.segments.addItem(self.tr("刷新点 {number}（{x:.1f}, {z:.1f}）")
                                          .format(number=number, x=x, z=z))
            except (OSError, ValueError, KeyError) as exc:
                self.message.setText(str(exc))
        if self.segments.count():
            self.segments.setCurrentRow(self.segments.count()-1)
        self._buttons()

    def _buttons(self):
        idle = self.phase == "idle"
        selected = self.segments.currentRow() >= 0
        self.new.setEnabled(idle)
        self.delete.setEnabled(idle and self.route is not None)
        self.routes.setEnabled(idle)
        self.segments.setEnabled(idle)
        self.append.setEnabled(idle and self.route is not None)
        self.redo.setEnabled(idle and selected)
        self.preview.setEnabled(idle and selected)
        self.start.setVisible(self.phase == "ready")
        self.save.setVisible(self.phase == "recording")
        self.cancel.setVisible(not idle)

    def _delete_route(self):
        route = self.route
        if route is None or self.job is not None:
            return
        key = route.directory.name
        dialog = Dialog(self, self.tr("删除路线"), self.tr("将「{name}」和已录制的全部路段移到回收站？").format(name=route.name),
                        ok_text=self.tr("删除路线"), cancel_text=self.tr("取消"), danger=True)
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        task = self.get_task(ShinyRouteTask) if self.executor else None
        if task and self.executor.current_task is task and task.config.get("刷闪路线") == key:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        try:
            self.store.delete(key)
            if task and task.config.get("刷闪路线") == key:
                task.config["刷闪路线"] = ""
        except (OSError, ValueError) as exc:
            self.message.setText(self.tr("删除路线失败。{error}").format(error=exc))
            return
        self._refresh()
        self.message.setText(self.tr("已将「{name}」移到回收站。").format(name=route.name))

    @Slot(str, str)
    def _progress(self, phase, text):
        self.phase = phase
        self.message.setText(text)
        self._buttons()
        if phase == "ready":
            self._return_to_editor()

    def _return_to_editor(self):
        window = self.window()
        if self.isVisible() and hasattr(window, "bring_to_front") and self.executor:
            game = self.executor.device_manager.hwnd_window
            if game and game.is_foreground():
                window.bring_to_front()
                if game.is_foreground() and not active_and_send_mouse_delta(int(window.winId()), only_activate=True):
                    QApplication.alert(window)

    def _launch(self, action, text):
        if self.job is not None:
            return
        if self.executor is None or self.executor.device_manager.capture_method is None:
            self.message.setText(self.tr("请先连接游戏窗口，再截图。"))
            return
        if self.executor.current_task or self.executor.current_job or self.executor.exclusive_owner:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        task = self.get_task(ShinyRouteTask)
        control = self.control = RecordingControl()
        signals = self.signals
        self.destroyed.connect(control.cancel.set)

        def work():
            with task.watching(control):
                return action(task, control)

        try:
            self._progress("working", text)
            self.job = self.executor.submit(work, name="Kibo route")
            self.job.future.add_done_callback(lambda f: KiboRouteTab._done(f, signals))
        except Exception as exc:
            self._finished(None, exc)

    @staticmethod
    def _done(future, signals):
        try:
            result = future.result()
        except Exception as exc:
            signals.finished.emit(None, exc)
        else:
            signals.finished.emit(result, None)

    @Slot(object, object)
    def _finished(self, result, error):
        if self.control:
            self.destroyed.disconnect(self.control.cancel.set)
        self.job = self.control = None
        if isinstance(error, SpecialKiboFound):
            text = self.tr("发现闪光奇波！已停止操作，请前往捕捉。")
        elif isinstance(error, (TaskDisabledException, CancelledError)):
            text = self.tr("已取消。")
        elif error:
            text = str(error)
        elif result and not result.sites:
            text = self.tr("路线已创建，可点击「录制下一段」。")
        elif result:
            text = self.tr("已保存路线。")
        else:
            text = self.tr("已到达本段终点。")
        self._progress("idle", text)
        index = self.segments.currentRow()
        if result and self.route and len(result.sites) > len(self.route.sites):
            index = len(result.sites)-1
        self._refresh(result.directory.name if result else None, index)
        if not isinstance(error, SpecialKiboFound):
            self._return_to_editor()

    def _new(self):
        library = self.kibos.templates()
        if not library:
            self.message.setText(self.tr("请先在奇波管理中注册奇波，再选择追踪目标。"))
            return
        dialog = _NewRouteDialog(self, library)
        try:
            if not dialog.exec():
                return
            name = dialog.name_edit.text().strip()
            item = next(item for item in library if item.uuid == dialog.target.currentData())
        finally:
            dialog.deleteLater()
        self._launch(lambda task, _: task.create_route(name, item, self.store), self.tr("正在读取初始传送点…"))

    def _record(self, index):
        route = self.route
        self._launch(lambda task, control: task.edit_segment(route, index, control, self.signals.progress.emit, self.store),
                     self.tr("正在确认起点并追踪奇波…"))

    def _preview(self):
        index, route = self.segments.currentRow(), self.route
        self._launch(lambda task, _: task.preview_segment(route, index),
                     self.tr("正在确认起点并回放…"))

    def _start_recording(self):
        self.control.start.set()
        self.start.hide()

    def _save_recording(self):
        self.control.save.set()
        self.save.hide()

    def _cancel(self):
        if self.job and self.control:
            self.control.cancel.set()
            self.job.cancel()
