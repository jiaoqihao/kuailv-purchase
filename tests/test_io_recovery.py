"""只模拟 USB、安卓界面和下载器管道，不打开浏览器或访问真实设备。"""

from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, Mock, patch

from purchase import android, cancellation, device, download


def xml(text):
    return f'<hierarchy><node package="{android.PACKAGE}" text="{text}"/></hierarchy>'


class UsbReadTests(unittest.TestCase):
    def setUp(self):
        api = Mock()
        self.ui = api.connect_usb.return_value
        self.ui.window_size.return_value = (1080, 2340)
        self.enterContext(patch.dict("sys.modules", {"uiautomator2": api}))
        self.enterContext(patch.object(android, "_executable", return_value="mock-adb"))
        self.foreground = self.enterContext(patch.object(android, "_check_foreground"))
        self.bridge = self.enterContext(patch.object(android, "_read", return_value=b"device"))
        self.phone = device.UsbDevice()
        self.phone.settle = Mock()
        self.foreground.reset_mock()
        self.bridge.reset_mock()

    def test_hierarchy_retries_once_after_read_error_or_truncated_xml(self):
        for failure in (OSError("private"), "<hierarchy>"):
            with self.subTest(failure=failure):
                self.ui.dump_hierarchy.reset_mock()
                self.foreground.reset_mock()
                self.ui.dump_hierarchy.side_effect = [failure, xml("新页面")]
                self.assertEqual(self.phone.capture().page.texts, ("新页面",))
                self.assertEqual(self.ui.dump_hierarchy.call_count, 2)
                self.assertEqual(self.foreground.call_count, 3)

    def test_still_incomplete_stops_without_exposing_raw_exception(self):
        self.ui.dump_hierarchy.side_effect = OSError("private")
        with self.assertRaisesRegex(device.Review, "USB") as problem:
            self.phone.capture()
        self.assertNotIn("private", str(problem.exception))
        self.assertEqual(self.ui.dump_hierarchy.call_count, 2)

    def test_offline_screenshot_rereads_hierarchy_too(self):
        self.ui.dump_hierarchy.side_effect = [xml("旧页面"), xml("新页面")]
        self.bridge.side_effect = [b"device", android.TransportInterrupted(),
                                   b"device", b"new-image", b"device"]
        with patch.object(self.phone, "_bitmap", side_effect=lambda raw: raw):
            frame, picture = self.phone.observe()
        self.assertEqual((frame.page.texts, picture), (("新页面",), b"new-image"))

    def test_missing_foreground_or_replaced_device_never_accepted(self):
        self.foreground.side_effect = RuntimeError("前台应用")
        with self.assertRaisesRegex(RuntimeError, "前台"):
            self.phone.capture()
        self.ui.dump_hierarchy.assert_not_called()
        self.foreground.side_effect = None
        self.bridge.side_effect = [b"device", b"new-device"]
        self.ui.dump_hierarchy.side_effect = [OSError("private"), xml("新页面")]
        with self.assertRaisesRegex(device.Review, "设备已变更"):
            self.phone.capture()
        self.ui.dump_hierarchy.assert_called_once()

    def test_late_reply_is_discarded_and_connection_cannot_tap(self):
        release, returned = Event(), Event()

        def delayed(**kwargs):
            release.wait(3)
            returned.set()
            return xml("迟到页面")

        self.ui.dump_hierarchy.side_effect = delayed
        try:
            with patch.object(device, "_UI_READ_TIMEOUT", 0.05):
                with self.assertRaisesRegex(device.Review, "超时"):
                    self.phone.capture()
        finally:
            release.set()
        self.assertTrue(returned.wait(2))
        with self.assertRaisesRegex(device.Review, "超时"):
            self.phone.tap((10, 20))
        self.ui.dump_hierarchy.assert_called_once()
        self.assertFalse(any("input" in c.args for c in self.bridge.call_args_list))

    def test_stop_interrupts_slow_read_without_retry(self):
        control = cancellation.Control()
        release = Event()

        def stop(**kwargs):
            control.stop(control.token)
            release.wait(3)
            return xml("旧画面")

        self.ui.dump_hierarchy.side_effect = stop
        try:
            with control.scope(), self.assertRaises(cancellation.Interrupted):
                self.phone.capture()
        finally:
            release.set()
        self.ui.dump_hierarchy.assert_called_once()
        self.phone.settle.assert_not_called()

    def test_search_box_timeout_never_enters_text_after_return(self):
        release, returned = Event(), Event()
        field = Mock(count=1, info={"password":False})

        def delayed(**kwargs):
            release.wait(3)
            returned.set()
            return field

        self.ui.side_effect = delayed
        try:
            with patch.object(device, "_UI_READ_TIMEOUT", 0.05):
                with self.assertRaisesRegex(device.Review, "超时"):
                    self.phone.enter_query("演练")
        finally:
            release.set()
        self.assertTrue(returned.wait(2))
        field.set_text.assert_not_called()

    def test_adb_failure_after_tap_is_never_replayed(self):
        self.bridge.side_effect = [b"device", android.TransportInterrupted()]
        with self.assertRaises(android.TransportInterrupted):
            self.phone.tap((10, 20))
        self.assertEqual(sum("tap" in c.args for c in self.bridge.call_args_list), 1)
        self.phone.settle.assert_not_called()


class TransportTests(unittest.TestCase):
    def test_only_transient_errors_are_retryable(self):
        for error, transient in ((b"device offline", True), (b"device unauthorized", False),
                                 (b"more than one device", False), (b"private", False)):
            with self.subTest(error=error), patch.object(
                    android.subprocess, "run", return_value=CompletedProcess([], 1, b"", error)):
                with self.assertRaises(RuntimeError) as problem:
                    android._read("mock", "-d", "get-serialno")
                self.assertEqual(isinstance(problem.exception, android.TransportInterrupted), transient)


class DownloadWatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.session = download.DownloadSession(mode="direct")
        self.open = self.enterContext(patch.object(download.subprocess, "Popen"))
        self.proc = self.open.return_value
        self.proc.poll.return_value = None
        self.killed = Event()
        self.proc.kill.side_effect = self.killed.set
        self.control = cancellation.Control()
        self.addCleanup(self.session.close)

    def blocked(self):
        self.assertTrue(self.killed.wait(3), "未能解除管道等待")
        return b""

    def test_stop_interrupts_download_and_new_scan_can_reconnect(self):
        def stop():
            self.control.stop(self.control.token)
            return self.blocked()

        self.proc.stdout.readline.side_effect = stop
        with self.control.scope(), self.assertRaises(cancellation.Interrupted):
            self.session.run(self.root, "2026-12-21")
        self.assertIsNone(self.session.process)
        self.proc.kill.assert_called_once()
        self.open.return_value = MagicMock()
        self.open.return_value.stdout.readline.return_value = b"ok\n"
        self.session.run(self.root, "2026-12-21")
        self.assertEqual(self.open.call_count, 2)

    def test_stopped_scan_does_not_open_session(self):
        self.control.stop(self.control.token)
        with self.control.scope(), self.assertRaises(cancellation.Interrupted):
            self.session.run(self.root, "2026-12-21")
        self.open.assert_not_called()

    def test_shipping_timeout_never_replays_submission(self):
        self.session.process = self.proc
        self.proc.stdout.readline.side_effect = self.blocked
        with patch.object(download, "_SESSION_TIMEOUT", 0.05):
            with self.assertRaisesRegex(ValueError, "超时.*只查询.*不要重复提交"):
                self.session._request(self.root, "2026-12-21", shipment={"order":"demo"})
        self.proc.stdin.write.assert_called_once()
        self.proc.kill.assert_called_once()
        self.assertIsNone(self.session.process)
        self.open.assert_not_called()

    def test_scan_cancellation_never_kills_separate_shipment_or_query(self):
        self.session.process = self.proc
        self.proc.stdout.readline.return_value = b"ok\n"
        self.control.stop(self.control.token)
        with self.control.scope():
            self.session._request(self.root, "2026-12-21", shipment={"order":"demo"})
            self.session._request(self.root, "2026-12-21", query={"order":"demo"})
        self.proc.kill.assert_not_called()
        self.assertEqual(self.proc.stdin.write.call_count, 2)
