import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent, QFont, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

from android.toolbox.device_observer import Observation, collect, parse_details, parse_foreground
from android.toolbox.observer_page import DeviceInfoPage, ForegroundPage
from android.toolbox.services import AppContext, Device


APP = QApplication.instance() or QApplication([])


class ParserTests(unittest.TestCase):
    def test_activity_owner_is_not_sdk_class_namespace(self):
        rows = dict(parse_foreground({
            "Activity": "mResumedActivity: ActivityRecord{abc u0 com.example.app/com.google.ads.AdActivity t3}",
            "Window": "mCurrentFocus=Window{abc u0 InputMethod}\nmTopFocusedDisplayId=0",
        }))
        self.assertEqual(rows["前台包名"], "com.example.app")
        self.assertIn("InputMethod", rows["焦点 Window"])
        self.assertEqual(rows["焦点显示屏"], "0")

    def test_missing_fields_are_not_zero(self):
        rows = dict(parse_details({}))
        self.assertEqual(rows["总内存"], "未提供")
        self.assertEqual(rows["电池温度"], "未提供")
        self.assertEqual(dict(parse_foreground({}))["前台包名"], "未提供")

    def test_window_details_belong_to_focused_window(self):
        rows = dict(parse_foreground({"Window":
            "mCurrentFocus=Window{b u0 InputMethod}\n"
            "Window #0 Window{a u0 App}:\n mDisplayId=0 ty=BASE_APPLICATION mFrame=[0,0][100,200]\n"
            "Window #1 Window{b u0 InputMethod}:\n mDisplayId=2 ty=INPUT_METHOD mFrame=[0,100][100,200]\n"}))
        self.assertEqual(rows["焦点显示屏"], "2")
        self.assertEqual(rows["Window 类型"], "INPUT_METHOD")
        self.assertEqual(rows["Window 边界"], "[0,100][100,200]")

    def test_memory_and_battery_units(self):
        rows = dict(parse_details({"内存": "MemTotal: 8388608 kB",
                                   "电池": "  level: 50\n  scale: 100\n  temperature: 321"}))
        self.assertEqual(rows["总内存"], "8.00 GiB")
        self.assertEqual(rows["电量"], "50%")
        self.assertEqual(rows["电池温度"], "32.1 °C")

    def test_all_queries_capture_serial_and_window_fallback(self):
        import subprocess
        outputs = ["mResumedActivity: ActivityRecord{x u0 a.b/.Main}", "",
                   "mCurrentFocus=Window{x u0 a.b/.Main}", "123"]
        with patch("android.toolbox.device_observer.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0, out, "") for out in outputs
        ]) as run:
            result = collect("adb", "phone-A", "foreground", threading.Event())
        self.assertEqual(dict(result.rows)["PID"], "123")
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:4], ["adb", "-s", "phone-A", "shell"])


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.context = AppContext(Path(self.folder.name))
        self.context.devices.refresh_timer.stop()
        self.context.devices.items = [Device("A", "device"), Device("B", "device")]
        self.manager = self.context.sessions
        self.manager.timer.stop()

    def tearDown(self):
        self.manager.close()
        self.context.devices.timer.stop()
        self.context.tasks.timer.stop()
        self.folder.cleanup()

    def test_consumers_share_one_session(self):
        self.manager.subscribe("one", "A", "foreground")
        self.manager.subscribe("two", "A", "foreground")
        self.assertEqual(len(self.manager.sessions), 1)
        self.manager.unsubscribe("one")
        self.assertFalse(self.manager.sessions[("A", "foreground")].stop.is_set())
        self.manager.unsubscribe("two")
        self.assertTrue(self.manager.sessions[("A", "foreground")].stop.is_set())

    def test_late_result_after_disconnect_is_discarded(self):
        self.manager.subscribe("one", "A", "foreground")
        session = self.manager.sessions[("A", "foreground")]
        session.busy = True
        result = Observation("A", "foreground", time.time(), (), "old")
        self.manager.events.put((("A", "foreground"), session, session.generation, result))
        received = []
        self.manager.updated.connect(received.append)
        self.context.devices.items = []
        self.manager.poll()
        self.assertEqual(received, [])

    def test_device_switch_clears_and_rejects_old_result(self):
        self.context.selected_serial = "A"
        page = ForegroundPage(self.context)
        page.show()
        APP.processEvents()
        page.receive(Observation("A", "foreground", time.time(), (("Activity", "a/.Main"),), "a"))
        self.context.selected_serial = "B"
        page.receive(Observation("A", "foreground", time.time(), (), "stale"))
        self.assertIsNone(page.snapshot)
        self.assertEqual(page.raw.toPlainText(), "")
        self.assertEqual(len(page.history), 0)
        page.close()

    def test_selection_signal_only_emits_changes(self):
        received = []
        self.context.selection_changed.connect(received.append)
        self.context.selected_serial = "A"
        self.context.selected_serial = "A"
        self.assertEqual(received, ["A"])


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.context = AppContext(Path(self.folder.name))
        self.context.devices.refresh_timer.stop()
        self.context.devices.timer.stop()
        self.context.tasks.timer.stop()
        self.context.sessions.timer.stop()
        self.context.metrics.timer.stop()
        self.context.devices.items = [Device("A", "device"), Device("B", "device")]
        self.context.selected_serial = "A"
        self.pages = []

    def tearDown(self):
        target = APP.focusWidget() or (self.pages[-1] if self.pages else None)
        if target:
            for key in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt):
                QTest.keyRelease(target, key)
        for page in self.pages:
            page.close()
            page.deleteLater()
        self.context.sessions.close()
        self.context.metrics.close()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        APP.processEvents()
        self.folder.cleanup()

    def page(self, page_type=ForegroundPage):
        page = page_type(self.context)
        self.pages.append(page)
        page.resize(640, 480)
        page.show()
        APP.processEvents()
        return page

    @staticmethod
    def observation(page, rows, serial="A"):
        return Observation(serial, page.kind, time.time(), tuple(rows), "raw " + str(rows))

    @staticmethod
    def select_text(view, text):
        cursor = view.document().find(text)
        if cursor.isNull():
            raise AssertionError(f"Missing text: {text}")
        view.setTextCursor(cursor)

    def test_both_overviews_support_partial_and_full_copy_as_literal_text(self):
        rows = (("Activity", "com.example/.Main"), ("焦点 Window", "Window{中文 <b>&原文</b>}"),
                ("读取状态", "第一条"), ("读取状态", "第二条\n下一行"))
        expected = "设备序列号: A\n" + "\n".join(f"{key}: {value}" for key, value in rows)
        for page_type in (DeviceInfoPage, ForegroundPage):
            with self.subTest(page=page_type.__name__):
                page = self.page(page_type)
                page.receive(self.observation(page, rows))
                view = page.values
                self.assertEqual(view.toPlainText(), expected)
                self.assertTrue(view.isReadOnly())
                self.select_text(view, "中文 <b>&原文</b>")
                view.setFocus()
                QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
                self.assertEqual(APP.clipboard().text(), "中文 <b>&原文</b>")
                QTest.keyClick(view, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
                QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
                self.assertEqual(APP.clipboard().text(), expected)
                QTest.keyClick(view, Qt.Key.Key_X)
                self.assertEqual(view.toPlainText(), expected)
                page.copy.click()
                self.assertEqual(APP.clipboard().text(), expected)
                self.assertEqual(page.copy.text(), "复制全部")
                self.assertGreaterEqual(view.document().find("Activity").charFormat().fontWeight(),
                                        QFont.Weight.DemiBold)

    def test_selection_keeps_visible_snapshot_while_history_and_sampling_advance(self):
        page = self.page()
        first = self.observation(page, [("Activity", "com.example/.First")])
        page.receive(first)
        shown = page.values.toPlainText()
        self.select_text(page.values, "com.example/.First")
        for activity in ("com.example/.Second", "com.example/.Latest"):
            latest = self.observation(page, [("Activity", activity)])
            page.receive(latest)
        self.assertEqual(page.values.toPlainText(), shown)
        self.assertEqual(page.values.textCursor().selectedText(), "com.example/.First")
        self.assertIs(page.snapshot, latest)
        self.assertEqual(len(page.history), 3)
        self.assertIn(("A", "foreground"), self.context.sessions.sessions)
        page.copy.click()
        self.assertEqual(APP.clipboard().text(), shown)
        cursor = page.values.textCursor()
        cursor.clearSelection()
        page.values.setTextCursor(cursor)
        APP.processEvents()
        self.assertIn("com.example/.Latest", page.values.toPlainText())
        page.copy.click()
        self.assertEqual(APP.clipboard().text(), page.values.toPlainText())

    def test_mouse_drag_and_double_click_are_protected_from_refresh(self):
        page = self.page()
        page.receive(self.observation(page, [("Activity", "com.example/.First")]))
        view = page.values
        cursor = view.document().find("example")
        cursor.setPosition(cursor.selectionStart())
        start = view.cursorRect(cursor).center()
        cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.MoveAnchor, 7)
        end = view.cursorRect(cursor).center()
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        page.receive(self.observation(page, [("Activity", "com.example/.Latest")]))
        self.assertIn("com.example/.First", view.toPlainText())
        QTest.mouseMove(view.viewport(), end)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertTrue(view.textCursor().hasSelection())
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(APP.clipboard().text(), "example")
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        self.assertTrue(view.textCursor().hasSelection())
        QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(APP.clipboard().text(), view.textCursor().selectedText())
        self.assertIn("com.example/.First", view.toPlainText())

    def test_standard_context_menu_copies_selected_text_during_refresh(self):
        page = self.page()
        page.receive(self.observation(page, [("Activity", "com.example/.First")]))
        self.select_text(page.values, "example")
        copied = []

        def choose_copy():
            menu = APP.activePopupWidget()
            if isinstance(menu, QMenu):
                try:
                    page.receive(self.observation(page, [("Activity", "com.example/.Latest")]))
                    action = next(action for action in menu.actions() if "Ctrl+C" in action.text())
                    action.trigger()
                    copied.append(APP.clipboard().text())
                finally:
                    menu.close()

        QTimer.singleShot(0, choose_copy)
        # Deliver the same context-menu event Windows produces after a right click.
        position = page.values.cursorRect().center()
        APP.sendEvent(page.values.viewport(), QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, position, page.values.viewport().mapToGlobal(position)))
        self.assertEqual(copied, ["example"])
        self.assertIn("com.example/.First", page.values.toPlainText())

    def test_switch_and_disconnect_clear_selection_and_pending_result(self):
        page = self.page()
        page.receive(self.observation(page, [("Activity", "com.example/.First")]))
        self.select_text(page.values, "example")
        page.receive(self.observation(page, [("Activity", "com.example/.Pending")]))
        self.context.selected_serial = "B"
        APP.processEvents()
        page.receive(self.observation(page, [("Activity", "com.example/.Stale")]))
        self.assertEqual(page.values.toPlainText(), "")
        self.assertFalse(page.copy.isEnabled())
        self.assertFalse(page.values.textCursor().hasSelection())
        page.receive(self.observation(page, [], serial="B"))
        self.assertEqual(page.values.toPlainText(), "设备序列号: B")
        self.select_text(page.values, "B")
        page.receive(self.observation(page, [("Activity", "com.example/.PendingB")], serial="B"))
        self.context.devices.items = []
        page.devices_changed([], "设备已断开")
        APP.processEvents()
        self.assertEqual(page.values.toPlainText(), "")
        self.assertIsNone(page.snapshot)
        self.assertFalse(page.copy.isEnabled())

    def test_long_values_wrap_and_refresh_keeps_scroll_position(self):
        page = self.page(DeviceInfoPage)
        rows = [("型号", "测试设备"), ("Activity", "com." + "verylongpackagename" * 30 + "/.Main")]
        rows.extend((f"指标 {index}", str(index)) for index in range(60))
        page.receive(self.observation(page, rows))
        page.resize(420, 380)
        APP.processEvents()
        self.assertEqual(page.values.horizontalScrollBar().maximum(), 0)
        self.assertIn(rows[1][1], page.values.toPlainText())
        scroll = page.values.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        previous = scroll.value()
        rows[-1] = ("指标 59", "更新值")
        page.receive(self.observation(page, rows))
        APP.processEvents()
        self.assertEqual(scroll.value(), previous)
        self.assertFalse(page.values.textCursor().hasSelection())


if __name__ == "__main__":
    unittest.main()
