from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QStyle, QVBoxLayout,
)

from .bundle_runtime import checked_path, read_manifest, runtime_root
from .services import Tools
from .widgets import Page, FileField, button, form, table, set_rows


class SettingsPage(Page):
    def __init__(self, context):
        super().__init__(context)
        preferences = context.preferences
        fields, layout = form()
        self.tool_fields = {}
        labels = {"adb": "ADB", "java": "Java", "keytool": "Keytool", "apktool": "Apktool JAR",
                  "build_tools": "Android Build Tools", "scrcpy": "scrcpy"}
        detected = context.tools.snapshot()
        for key in Tools.KEYS:
            widget = FileField(str(preferences.get("tools/" + key)), directory=key == "build_tools")
            widget.edit.setPlaceholderText(detected[key] or "未发现")
            self.tool_fields[key] = widget
            layout.addRow(labels[key], widget)
        self.output = FileField(str(preferences.output), directory=True)
        layout.addRow("工作输出目录", self.output)
        self.keystore = FileField(str(preferences.get("signing/key", str(preferences.root / "signing" / "lab.jks"))))
        layout.addRow("签名密钥", self.keystore)
        self.alias = QLineEdit(str(preferences.get("signing/alias", "android-lab")))
        layout.addRow("签名别名", self.alias)
        self.layout.addWidget(fields)
        actions = QHBoxLayout()
        actions.addWidget(button("保存设置", lambda: self.guard(self.save), QStyle.StandardPixmap.SP_DialogSaveButton, True))
        actions.addWidget(button("自动发现工具", self.reset_tools, QStyle.StandardPixmap.SP_BrowserReload))
        self.licenses_button = button("第三方许可", lambda: self.guard(self.show_licenses),
                                      QStyle.StandardPixmap.SP_DialogHelpButton)
        self.licenses_button.setEnabled(bool(read_manifest()))
        actions.addWidget(self.licenses_button)
        actions.addStretch()
        self.layout.addLayout(actions)
        self.dependencies = table(["工具", "实际使用路径", "状态"])
        self.layout.addWidget(self.dependencies, 1)
        self.check()

    def show_licenses(self):
        manifest = read_manifest()
        if not manifest:
            return
        runtime = runtime_root()
        dialog = QDialog(self)
        dialog.setWindowTitle("第三方组件与许可")
        screen = dialog.screen().availableGeometry()
        dialog.resize(min(840, screen.width() - 40), min(620, screen.height() - 40))
        layout = QVBoxLayout(dialog)
        versions = QLabel(" · ".join(f"{name} {item['version']}" for name, item in manifest["components"].items()))
        versions.setWordWrap(True)
        layout.addWidget(versions)
        choices = QComboBox()
        choices.setMinimumContentsLength(20)
        choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        choices.addItem("组件来源与许可说明", manifest["notices"])
        for name, component in manifest["components"].items():
            for path in component["licenses"]:
                choices.addItem(name + " · " + path, path)
        layout.addWidget(choices)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        layout.addWidget(text, 1)

        def display():
            try:
                path = checked_path(runtime, choices.currentData())
                text.setPlainText(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, RuntimeError) as exc:
                text.setPlainText("无法读取许可文件：" + str(exc))

        choices.currentIndexChanged.connect(display)
        display()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def save(self):
        if not self.output.text() or not self.keystore.text() or not self.alias.text().strip():
            raise ValueError("输出目录、密钥路径和签名别名不能为空。")
        preferences = self.context.preferences
        for key, widget in self.tool_fields.items():
            preferences.set("tools/" + key, widget.text())
        preferences.set("output", self.output.text())
        preferences.set("signing/key", self.keystore.text())
        preferences.set("signing/alias", self.alias.text().strip())
        self.check()
        self.context.devices.refresh()
        self.context.tools.changed.emit()
        self.notify("设置已保存。")

    def reset_tools(self):
        for key, widget in self.tool_fields.items():
            widget.edit.clear()
            self.context.preferences.set("tools/" + key, "")
        self.check()
        self.context.devices.refresh()
        self.context.tools.changed.emit()

    def check(self):
        tools = self.context.tools.snapshot()
        rows = []
        for key in Tools.KEYS:
            try:
                Tools.require(tools, key)
                status = "可用"
            except RuntimeError:
                status = "缺失 / 无效"
            rows.append((key, tools[key], status))
            self.tool_fields[key].edit.setPlaceholderText(tools[key] or "未发现")
        set_rows(self.dependencies, rows)
