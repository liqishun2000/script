from pathlib import Path

from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QStyle

from .screen_control import QUALITY
from .widgets import FileField, Page, button, form, set_rows, table


class ScreenPage(Page):
    def __init__(self, context):
        super().__init__(context)
        fields, layout = form()
        self.quality = QComboBox()
        self.quality.addItems([entry[0] for entry in QUALITY])
        self.quality.setCurrentIndex(1)
        layout.addRow("画质", self.quality)
        self._shown_screenshot_directory = str(context.preferences.screenshot_directory)
        self.screenshot_directory = FileField(self._shown_screenshot_directory, directory=True)
        layout.addRow("截图目录", self.screenshot_directory)
        self.layout.addWidget(fields)
        directory_actions = QHBoxLayout()
        self.save_directory_button = button("保存目录", lambda: self.guard(self.save_screenshot_directory),
                                            QStyle.StandardPixmap.SP_DialogSaveButton)
        self.reset_directory_button = button("恢复默认", lambda: self.guard(self.reset_screenshot_directory),
                                             QStyle.StandardPixmap.SP_DialogResetButton)
        directory_actions.addWidget(self.save_directory_button)
        directory_actions.addWidget(self.reset_directory_button)
        directory_actions.addStretch()
        self.layout.addLayout(directory_actions)
        directory_hint = QLabel("保存后所有设备共用，截图时自动创建目录；默认保存在工作输出目录的 screenshots 文件夹。")
        directory_hint.setWordWrap(True)
        directory_hint.setObjectName("category")
        self.layout.addWidget(directory_hint)
        actions = QHBoxLayout()
        actions.addWidget(button("打开屏幕控制", lambda: self.guard(self.open),
                                 QStyle.StandardPixmap.SP_ComputerIcon, True))
        actions.addStretch()
        self.layout.addLayout(actions)
        self.windows = table(["设备", "窗口"])
        self.windows.cellDoubleClicked.connect(lambda row, _: self.activate(row))
        self.layout.addWidget(self.windows, 1)
        context.screens.changed.connect(self.render)
        context.tools.changed.connect(self.sync_screenshot_directory)
        self.render()

    def save_screenshot_directory(self):
        value = self.screenshot_directory.text()
        if not value:
            raise ValueError("截图目录不能为空；如需使用默认目录，请点击恢复默认。")
        preferences = self.context.preferences
        directory = Path(value).expanduser()
        default = preferences.output / "screenshots"
        if directory == default:
            preferences.set(preferences.SCREENSHOT_DIRECTORY, "")
        elif directory.is_absolute():
            preferences.set(preferences.SCREENSHOT_DIRECTORY, str(directory))
        else:
            raise ValueError("请输入截图目录的完整绝对路径。")
        self._shown_screenshot_directory = str(preferences.screenshot_directory)
        self.screenshot_directory.edit.setText(self._shown_screenshot_directory)
        self.notify("截图目录已保存：" + self._shown_screenshot_directory)

    def reset_screenshot_directory(self):
        preferences = self.context.preferences
        preferences.set(preferences.SCREENSHOT_DIRECTORY, "")
        self._shown_screenshot_directory = str(preferences.screenshot_directory)
        self.screenshot_directory.edit.setText(self._shown_screenshot_directory)
        self.notify("截图目录已恢复默认：" + self._shown_screenshot_directory)

    def sync_screenshot_directory(self):
        if self.screenshot_directory.text() == self._shown_screenshot_directory:
            self._shown_screenshot_directory = str(self.context.preferences.screenshot_directory)
            self.screenshot_directory.edit.setText(self._shown_screenshot_directory)

    def open(self):
        self.context.screens.open(self.context.target(), self.quality.currentIndex())

    def activate(self, row):
        item = self.windows.item(row, 0)
        if item:
            self.guard(lambda: self.context.screens.open(item.text()))

    def render(self):
        set_rows(self.windows, [(serial, "已打开") for serial in self.context.screens.windows])
