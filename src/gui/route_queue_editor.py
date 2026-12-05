"""Ordered route selections in the one-time task settings."""

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.config_editors import ConfigEditor
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget


class _RouteChoice(ComboBox):
    def __init__(self, provider):
        super().__init__()
        self.provider = provider
        self.setPlaceholderText(og.app.tr("选择路线"))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(80)

    def showPopup(self):
        self.refresh(self.provider(), self.currentData())
        super().showPopup()

    def refresh(self, choices, selected):
        # Opening the menu or returning from route management must never silently
        # substitute the first available route for a missing one.
        with QSignalBlocker(self):
            self.clear()
            for key, label in choices.items():
                self.addItem(label, key)
            if selected and selected not in choices:
                self.addItem(og.app.tr("不可用 · {route}").format(route=selected), selected)
                self.model().item(self.count() - 1).setEnabled(False)
            if not choices:
                self.addItem(og.app.tr("请先在路线管理中录制路线，再选择路线。"))
                self.model().item(self.count() - 1).setEnabled(False)
            self.setCurrentIndex(self.findData(selected) if selected else -1)
            self.setToolTip(self.currentText() or (self.placeholderText() if choices else self.itemText(0)))


class _QueueRow(QWidget):
    def __init__(self, editor, index):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(Label(str(index + 1), "secondary"))
        self.combo = _RouteChoice(editor.provider)
        self.combo.setAccessibleName(f"{og.app.tr('路线')} {index + 1}")
        self.combo.currentIndexChanged.connect(lambda: editor._select(index, self))
        layout.addWidget(self.combo, 1)

        def action(symbol, label, offset):
            button = Button(symbol, size="small")
            button.setToolTip(og.app.tr(label))
            button.setAccessibleName(f"{og.app.tr(label)} {index + 1}")
            button.clicked.connect(lambda: editor._edit(index, offset))
            layout.addWidget(button)
            return button

        self.up = action("↑", "上移", -1)
        self.down = action("↓", "下移", 1)
        self.remove = action("×", "移除", 0)


class RouteQueueEditor(ConfigEditor):
    def __init__(self, description, config, key, provider):
        super().__init__(description, config, key)
        self.provider = provider
        # Use the full width below the title so long route names can be elided.
        column = self.layout().itemAt(0).layout()
        self.layout().removeItem(self._control_box)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        column.addLayout(self.rows)
        self.add_button = Button(og.app.tr("新增"))
        self.add_button.clicked.connect(self._append)
        column.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.update_value()

    def showEvent(self, event):
        super().showEvent(event)
        self.update_value()

    def _values(self):
        # Leave a blank selector for the first entry, including after a reset.
        return [key if isinstance(key, str) else "" for key in self.config.get(self.key, [])] or [""]

    def _save(self, values):
        self.update_config([] if values == [""] else values)

    def _append(self):
        self._save([*self._values(), ""])
        self.update_value()
        self.rows.itemAt(self.rows.count() - 1).widget().combo.setFocus()

    def _select(self, index, row):
        values = self._values()
        values[index] = row.combo.currentData() or ""
        row.combo.setToolTip(row.combo.currentText())
        row.remove.setEnabled(bool(values[index]) or len(values) > 1)
        self._save(values)

    def _edit(self, index, offset):
        values = self._values()
        value = values.pop(index)
        if offset:
            values.insert(index + offset, value)
        self._save(values)
        self.update_value()

    def update_value(self):
        values = self._values()
        choices = self.provider()
        while self.rows.count() > len(values):
            row = self.rows.takeAt(self.rows.count() - 1).widget()
            row.hide()
            row.deleteLater()
        for index, value in enumerate(values):
            if index == self.rows.count():
                self.rows.addWidget(_QueueRow(self, index))
            row = self.rows.itemAt(index).widget()
            row.combo.refresh(choices, value)
            row.up.setEnabled(index > 0)
            row.down.setEnabled(index + 1 < len(values))
            row.remove.setEnabled(bool(value) or len(values) > 1)
