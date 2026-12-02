from threading import Thread

from ok import Icon, og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLineEdit, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget

from src.core.game_window import ManualCaptureError, capture_manual_frame
from src.data.kibo_templates import KiboTemplate, KiboTemplateStore, kibo_store, match_kibo
from src.image.kibo_portraits import read_kibo_panel


class _CaptureResult(QObject):
    finished = Signal(object, str, str)


def _capture(device, result):
    # 独立信号源允许用户在截图过程中切换语言或关闭页面。
    try:
        panel = read_kibo_panel(capture_manual_frame(device))
    except ManualCaptureError as exc:
        result.finished.emit(None, str(exc), "")
    except Exception as exc:
        result.finished.emit(None, "截图失败。{error}", str(exc))
    else:
        result.finished.emit(panel, "", "")


class KiboEntry(Card):
    def __init__(self, page, image, template: KiboTemplate | None = None, *, library=False):
        super().__init__(page)
        self.page = page
        self.image = image
        self.template = template
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 6, 10, 6)
        preview = Label()
        side = 48 if library else 64
        preview.setFixedSize(side, side)
        preview.setAlignment(Qt.AlignCenter)
        h, w = image.shape[:2]
        pixmap = QPixmap.fromImage(QImage(image.data, w, h, image.strides[0], QImage.Format_BGR888))
        preview.setPixmap(pixmap.scaled(preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        row.addWidget(preview)

        self.label = Label()
        self.label.setTextFormat(Qt.PlainText)
        self.editor = QLineEdit()
        self.editor.setAccessibleName(page.tr("奇波名"))
        self.editor.setPlaceholderText(page.tr("奇波名"))
        self.editor.returnPressed.connect(self.edit_or_save)
        self.names = QStackedWidget()
        self.names.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.names.addWidget(self.label)
        self.names.addWidget(self.editor)
        self.edit_button = Button(page.tr("编辑"))
        self.edit_button.clicked.connect(self.edit_or_save)
        if library:
            row.addWidget(self.names, 2)
            filename = Label(template.filename, "secondary")
            filename.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            filename.setAccessibleName(page.tr("模板名"))
            filename.setToolTip(template.filename)
            filename.setTextInteractionFlags(Qt.TextSelectableByMouse)
            row.addWidget(filename, 3)
            row.addWidget(self.edit_button)
            delete = Button(page.tr("删除"))
            delete.clicked.connect(lambda: page.delete_template(template.uuid))
            row.addWidget(delete)
        else:
            fields = QVBoxLayout()
            fields.setSpacing(3)
            fields.addWidget(self.names)
            fields.addWidget(self.edit_button, alignment=Qt.AlignLeft)
            row.addLayout(fields, 1)
        self.bind(template)

    def bind(self, template, *, finish=False):
        self.template = template
        name = template.name if template else self.page.tr("未知")
        self.label.setText(name)
        self.label.setToolTip(name)
        if finish:
            self.names.setCurrentWidget(self.label)
            self.edit_button.setText(self.page.tr("编辑"))

    def edit_or_save(self):
        if self.names.currentWidget() is self.editor:
            self.page.save_entry(self)
            return
        self.editor.setText(self.template.name if self.template else "")
        self.names.setCurrentWidget(self.editor)
        self.edit_button.setText(self.page.tr("保存"))
        self.editor.setFocus()
        self.editor.selectAll()


class KiboTab(CustomTab):
    name = "奇波管理"
    icon = Icon.GAME
    add_after_default_tabs = False

    def __init__(self, store: KiboTemplateStore = kibo_store):
        super().__init__()
        self.store = store
        self.cards: list[KiboEntry] = []
        self.library: dict[str, KiboEntry] = {}
        self.columns = 0
        self.capture_result = _CaptureResult()
        self.capture_result.finished.connect(self._on_capture_finished)
        header = QHBoxLayout()
        header.addWidget(Label(self.tr("当前奇波"), "subtitle"))
        self.capture_button = Button(self.tr("截图"), variant="primary")
        self.capture_button.clicked.connect(self.capture)
        header.addWidget(self.capture_button)
        header.addStretch()
        self.addLayout(header)
        self.current = QWidget()
        self.grid = QGridLayout(self.current)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.add_widget(self.current)
        self.message = Label(self.tr("请在地图探索度页展开「星结奇波」。"), "secondary", word_wrap=True)
        self.add_widget(self.message)
        self.add_widget(Label(self.tr("全部模板"), "subtitle"))
        self.rows = QVBoxLayout()
        self.addLayout(self.rows)
        self.vBoxLayout.addStretch()

    def _status(self, text):
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _library_error(self, exc):
        self.logger.error("Kibo template library", exc)
        self._status(self.tr("读写奇波模板失败。{error}").format(error=exc))

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_library()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "grid"):
            self._layout_cards()

    def _layout_cards(self, *, force=False):
        columns = max(1, min(3, (self.viewport().width() - 56) // 192))
        if not force and columns == self.columns:
            return
        for i in range(3):
            self.grid.setColumnStretch(i, int(i < columns))
        for i, card in enumerate(self.cards):
            self.grid.addWidget(card, i // columns, i % columns)
        self.columns = columns

    @Slot()
    def capture(self):
        if not self.capture_button.isEnabled():
            return
        device = getattr(self.executor, "device_manager", None) or og.device_manager
        if getattr(device, "capture_method", None) is None:
            self._on_capture_finished(None, "请先连接游戏窗口，再截图。", "")
            return
        self.capture_button.setEnabled(False)
        self.current.setEnabled(False)
        self._status(self.tr("正在截取奇波头像…"))
        Thread(target=_capture, args=(device, self.capture_result), name="KiboCapture", daemon=True).start()

    @Slot(object, str, str)
    def _on_capture_finished(self, panel, message, error):
        self.capture_button.setEnabled(True)
        self.current.setEnabled(True)
        for card in self.cards:
            self.grid.removeWidget(card)
            card.hide()
            card.deleteLater()
        self.cards = [KiboEntry(self, portrait.image) for portrait in panel.portraits] if panel else []
        self._layout_cards(force=True)
        if message:
            self._status(self.tr(message).format(error=error))
        elif panel is None:
            self._status(self.tr("请在地图探索度页展开「星结奇波」。"))
        elif not self.cards:
            self._status(self.tr("当前画面没有完整且已发现的奇波。"))
        else:
            self._status("")
        self.refresh_library()

    def refresh_library(self, *, saved_id=None):
        try:
            templates = self.store.templates()
        except (OSError, ValueError) as exc:
            self._library_error(exc)
            return
        by_id = {item.uuid: item for item in templates}
        for key in self.library.keys() - by_id.keys():
            row = self.library.pop(key)
            self.rows.removeWidget(row)
            row.hide()
            row.deleteLater()
        for i, item in enumerate(templates):
            row = self.library.get(item.uuid)
            if row is None:
                row = self.library[item.uuid] = KiboEntry(self, item.image, item, library=True)
            row.bind(item, finish=item.uuid == saved_id)
            if self.rows.indexOf(row) != i:
                self.rows.insertWidget(i, row)
        for card in self.cards:
            item = match_kibo(card.image, templates)
            changed = card.template is not None and (item is None or card.template.uuid != item.uuid)
            card.bind(item, finish=changed or (item is not None and item.uuid == saved_id))

    def save_entry(self, entry):
        name = entry.editor.text().strip()
        if not name:
            self._status(self.tr("请输入奇波名。"))
            entry.editor.setFocus()
            return
        try:
            if entry.template:
                item = self.store.rename(entry.template.uuid, name)
            else:
                item = self.store.register(entry.image, name)
        except (OSError, ValueError) as exc:
            self._library_error(exc)
            return
        entry.bind(item, finish=True)
        self._status("")
        self.refresh_library(saved_id=item.uuid)

    def delete_template(self, key):
        try:
            self.store.delete(key)
        except (OSError, ValueError) as exc:
            self._library_error(exc)
            return
        self._status("")
        self.refresh_library()
