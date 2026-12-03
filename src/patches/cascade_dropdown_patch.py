"""Extend the native config editor factory for grouped choices and collapsible text."""

from functools import wraps

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.tasks import config_form
from ok.ui.qt.tasks.config_editors import ConfigEditor
from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QMenu

from src.gui.collapsible_text_editor import CollapsibleTextEditor

_PATCH_INSTALLED = False


class GroupedDropDownEditor(ConfigEditor):
    def __init__(self, description, config, key, groups, labels=None):
        self.labels = labels or {}
        self.button = Button()
        super().__init__(description, config, key, self.button)
        menu = QMenu(self.button)
        for label, values in groups.items():
            submenu = menu.addMenu(og.app.tr(label))
            for value in values:
                action = submenu.addAction(og.app.tr(self.labels.get(value, value)))
                action.setData(value)
        menu.triggered.connect(self._select)
        self.button.setMenu(menu)
        self.update_value()

    def _select(self, action):
        value = action.data()
        if value is not None:
            self.update_config(value)
            self.update_value()

    def update_value(self):
        value = self.config[self.key]
        self.button.setText(og.app.tr(self.labels.get(value, value)))


class _LiveComboBox(ComboBox):
    about_to_show = Signal()

    def showPopup(self):
        self.about_to_show.emit()
        super().showPopup()


class LiveDropDownEditor(ConfigEditor):
    """Use the standard settings combo while keeping labels separate from saved keys."""

    def __init__(self, description, config, key, spec):
        self.provider = spec["options_provider"]
        self.combo_box = _LiveComboBox()
        super().__init__(description, config, key, self.combo_box)
        placeholder = spec.get("placeholder", key)
        self.combo_box.setPlaceholderText(og.app.tr(placeholder))
        self.empty_text = og.app.tr(spec.get("empty_text", placeholder))
        self.combo_box.about_to_show.connect(self.update_value)
        self.combo_box.currentIndexChanged.connect(self._select)
        self.update_value()

    def showEvent(self, event):
        # The route manager can select or delete a route while the task page is hidden.
        super().showEvent(event)
        self.update_value()

    def _select(self, index):
        value = self.combo_box.itemData(index)
        if value is not None:
            self.combo_box.setToolTip(self.combo_box.currentText())
            self.update_config(value)

    def update_value(self):
        choices = self.provider()
        combo = self.combo_box
        # Repopulating a combo can select its first item. Only user edits should change the saved route.
        with QSignalBlocker(combo):
            combo.clear()
            for value, label in choices.items():
                combo.addItem(label, value)
            if not choices:
                combo.addItem(self.empty_text)
                combo.model().item(0).setEnabled(False)
            combo.setCurrentIndex(combo.findData(self.config.get(self.key)) if choices else -1)
            combo.setToolTip(combo.currentText() if choices else self.empty_text)


def install_cascade_dropdown_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    original = config_form.config_editor

    @wraps(original)
    def config_editor(config_type, config_desc, config, key, value, task):
        spec = (config_type or {}).get(key)
        if isinstance(spec, dict) and spec.get("type") == "drop_down" and callable(spec.get("options_provider")):
            return LiveDropDownEditor(config_desc, config, key, spec)
        if isinstance(spec, dict) and spec.get("type") == "drop_down" and spec.get("option_groups"):
            return GroupedDropDownEditor(config_desc, config, key, spec["option_groups"], spec.get("option_labels"))
        if isinstance(spec, dict) and spec.get("type") == "text_edit" and spec.get("collapsible"):
            return CollapsibleTextEditor(config_desc, config, key)
        return original(config_type, config_desc, config, key, value, task)

    config_form.config_editor = config_editor
    _PATCH_INSTALLED = True
