import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QProcess
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from android.toolbox.screen_control import ScreenWindow, scrcpy_arguments
from android.toolbox.screen_page import ScreenPage
from android.toolbox.services import AppContext, Device, Preferences, Tools


APP = QApplication.instance() or QApplication([])


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.context = AppContext(Path(self.folder.name))
        self.context.devices.refresh_timer.stop()
        self.context.devices.items = [Device("phone-A", "device"), Device("phone-B", "device")]
        self.require = patch.object(Tools, "require")
        self.require.start()
        self.start = patch.object(ScreenWindow, "start")
        self.start.start()

    def tearDown(self):
        self.context.screens.close()
        self.context.sessions.close()
        self.context.devices.timer.stop()
        self.context.tasks.timer.stop()
        APP.processEvents()
        self.require.stop()
        self.start.stop()
        self.folder.cleanup()

    def test_reopen_reuses_window_and_selection_does_not_retarget(self):
        window = self.context.screens.open("phone-A")
        self.context.selected_serial = "phone-B"
        self.assertIs(window, self.context.screens.open("phone-A"))
        self.assertEqual(window.serial, "phone-A")
        self.assertEqual(len(self.context.screens.windows), 1)

    def test_disconnect_pauses_and_same_serial_reconnects(self):
        window = self.context.screens.open("phone-A")
        window.devices_changed([Device("phone-B", "device")], "")
        self.assertTrue(window.retry_on_connect)
        self.assertTrue(all(not button.isEnabled() for button in window.keys))
        with patch.object(window, "start") as start:
            window.devices_changed([Device("phone-A", "device")], "")
            start.assert_called_once()

    def test_close_removes_only_its_window(self):
        first = self.context.screens.open("phone-A")
        second = self.context.screens.open("phone-B")
        first.close()
        self.assertEqual(list(self.context.screens.windows), ["phone-B"])
        self.assertFalse(second.closed)

    def test_keyboard_command_captures_original_device(self):
        window = self.context.screens.open("phone-A")
        window.hwnd = 123
        self.context.selected_serial = "phone-B"
        with patch.object(QProcess, "start") as start:
            window.key(3)
            self.assertEqual(start.call_args.args[1], ["-s", "phone-A", "shell", "input", "keyevent", "3"])

    def test_disconnected_window_rejects_keys(self):
        window = self.context.screens.open("phone-A")
        with patch.object(QProcess, "start") as start:
            window.key(3)
            start.assert_not_called()

    def test_arguments_preserve_serial_and_finite_quality(self):
        args = scrcpy_arguments("192.168.1.2:5555", 1)
        self.assertEqual(args[:2], ["--serial", "192.168.1.2:5555"])
        self.assertIn("--no-audio", args)
        self.assertIn("--max-size=1080", args)
        self.assertIn("--render-driver=software", args)
        self.assertNotIn("--kill-adb-on-close", args)

    @staticmethod
    def png_data():
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        image.fill(0xff167ba3)
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise AssertionError("Could not create test image")
        buffer.close()
        return bytes(data)

    def screenshot_callback(self, window):
        with patch.object(window, "run_command") as command:
            window.screenshot()
        args, callback = command.call_args.args
        self.assertEqual(args, ["exec-out", "screencap", "-p"])
        return callback

    def test_screenshot_directory_browse_save_and_reload(self):
        page = ScreenPage(self.context)
        default = self.context.preferences.output / "screenshots"
        self.assertEqual(page.screenshot_directory.text(), str(default))
        self.assertEqual(self.context.preferences.screenshot_directory, default)
        target = Path(self.folder.name) / "截图 保存" / "nested"
        with patch("android.toolbox.widgets.QFileDialog.getExistingDirectory", return_value=str(target)) as choose:
            page.screenshot_directory.browse_button.click()
            choose.assert_called_once()
        self.assertEqual(self.context.preferences.screenshot_directory, default)
        page.save_directory_button.click()
        self.assertEqual(self.context.preferences.screenshot_directory, target)
        self.assertEqual(Preferences(Path(self.folder.name)).screenshot_directory, target)
        self.assertEqual(ScreenPage(self.context).screenshot_directory.text(), str(target))

    def test_screenshot_directory_validation_reset_and_follow_default(self):
        page = ScreenPage(self.context)
        preferences = self.context.preferences
        default = preferences.output / "screenshots"
        page.save_directory_button.click()
        self.assertEqual(preferences.get(preferences.SCREENSHOT_DIRECTORY), "")
        for invalid in ("", "relative/directory"):
            with self.subTest(invalid=invalid):
                page.screenshot_directory.edit.setText(invalid)
                page.save_directory_button.click()
                self.assertTrue(page.notice.property("error"))
                self.assertEqual(preferences.screenshot_directory, default)
        custom = Path(self.folder.name) / "custom"
        page.screenshot_directory.edit.setText(str(custom))
        page.save_directory_button.click()
        self.assertEqual(preferences.screenshot_directory, custom)
        preferences.set("output", str(Path(self.folder.name) / "custom workspace"))
        self.context.tools.changed.emit()
        self.assertEqual(page.screenshot_directory.text(), str(custom))
        self.assertEqual(preferences.screenshot_directory, custom)
        preferences.set("output", str(default.parent))
        self.context.tools.changed.emit()
        page.reset_directory_button.click()
        self.assertEqual(preferences.get(preferences.SCREENSHOT_DIRECTORY), "")
        self.assertEqual(page.screenshot_directory.text(), str(default))
        self.assertEqual(Preferences(Path(self.folder.name)).screenshot_directory, default)
        new_output = Path(self.folder.name) / "another workspace"
        preferences.set("output", str(new_output))
        self.context.tools.changed.emit()
        self.assertEqual(page.screenshot_directory.text(), str(new_output / "screenshots"))
        self.assertEqual(preferences.screenshot_directory, new_output / "screenshots")
        page.screenshot_directory.edit.setText(str(custom))
        preferences.set("output", str(Path(self.folder.name) / "third workspace"))
        self.context.tools.changed.emit()
        self.assertEqual(page.screenshot_directory.text(), str(custom))

    def test_screenshots_share_directory_and_capture_setting_at_start(self):
        page = ScreenPage(self.context)
        first = self.context.screens.open("phone-A")
        second = self.context.screens.open("phone-B")
        initial = Path(self.folder.name) / "截图 one" / "nested"
        later = Path(self.folder.name) / "截图 two"
        page.screenshot_directory.edit.setText(str(initial))
        page.save_directory_button.click()
        pending = self.screenshot_callback(first)
        page.screenshot_directory.edit.setText(str(later))
        page.save_directory_button.click()
        pending(self.png_data())
        self.screenshot_callback(first)(self.png_data())
        self.screenshot_callback(second)(self.png_data())
        first_capture = list(initial.glob("phone-A-*.png"))
        later_first = list(later.glob("phone-A-*.png"))
        later_second = list(later.glob("phone-B-*.png"))
        self.assertEqual(len(first_capture), 1)
        self.assertEqual(len(later_first), 1)
        self.assertEqual(len(later_second), 1)
        for path in first_capture + later_first + later_second:
            self.assertFalse(QImage(str(path)).isNull())
        self.assertIn(str(later_first[0]), first.statusBar().currentMessage())
        self.assertIn(str(later_second[0]), second.logs.toPlainText())
        page.reset_directory_button.click()
        self.screenshot_callback(second)(self.png_data())
        default_capture = list(self.context.preferences.output.joinpath("screenshots").glob("phone-B-*.png"))
        self.assertEqual(len(default_capture), 1)

    def test_screenshot_default_directory_and_invalid_image(self):
        window = self.context.screens.open("phone-A")
        callback = self.screenshot_callback(window)
        callback(b"not a png")
        self.assertIn("未收到有效图像", window.statusBar().currentMessage())
        self.assertFalse(self.context.preferences.screenshot_directory.exists())
        self.screenshot_callback(window)(self.png_data())
        images = list(self.context.preferences.output.joinpath("screenshots").glob("phone-A-*.png"))
        self.assertEqual(len(images), 1)
        self.assertFalse(QImage(str(images[0])).isNull())

    def test_screenshot_save_failure_displays_path_and_reason(self):
        window = self.context.screens.open("phone-A")
        target = Path(self.folder.name) / "not a directory"
        target.touch()
        self.context.preferences.set(self.context.preferences.SCREENSHOT_DIRECTORY, str(target))
        self.screenshot_callback(window)(self.png_data())
        self.assertIn("截图保存失败", window.statusBar().currentMessage())
        self.assertIn(str(target), window.logs.toPlainText())
        self.assertIn("not a directory", window.logs.toPlainText())
        self.assertFalse(window.dock.isHidden())
        target = Path(self.folder.name) / "write denied"
        self.context.preferences.set(self.context.preferences.SCREENSHOT_DIRECTORY, str(target))
        with patch("android.toolbox.screen_control.QImageWriter") as writer:
            writer.return_value.write.return_value = False
            writer.return_value.errorString.return_value = "Permission denied"
            self.screenshot_callback(window)(self.png_data())
        self.assertIn(str(target), window.statusBar().currentMessage())
        self.assertIn("Permission denied", window.logs.toPlainText())


if __name__ == "__main__":
    unittest.main()
