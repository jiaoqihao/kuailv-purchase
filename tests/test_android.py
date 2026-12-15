"""只使用内存 XML 和模拟的 adb 返回值，测试不接触真实设备。"""

import json
import os
import subprocess
import unittest
from unittest.mock import patch

from purchase import android


XML = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
    <node package="com.example.shop" text="当前地址：测试市甲街1号 13800138000">
        <node text="门店：甲店（总仓）" content-desc="切换门店" />
        <node hint="搜索商品" />
        <node text="我买过" />
        <node text="选规格" />
        <node content-desc="加入购物车" />
        <node text="缺货" visible-to-user="false" />
        <node text="密码内容" password="true" />
    </node>
</hierarchy>"""

APP = "com.sjst.xgfe.android.kmall"
APP_XML = XML.replace("com.example.shop", APP)
FOREGROUND = f"    mResumedActivity: ActivityRecord{{abc u0 {APP}/.MainActivity t123}}\r\n"
TOP = f"  topResumedActivity=ActivityRecord{{abc u0 {APP}/com.example.MainActivity t123}}"
CHECK = ["mock-adb", "-d", "shell", "dumpsys", "activity", "activities"]
DUMP = ["mock-adb", "-d", "shell", "-tt", "uiautomator", "dump", "/dev/tty"]


class PageTest(unittest.TestCase):
    def test_visible_labels_only_and_no_sensitive_repr(self):
        page = android.parse_screen("""<hierarchy><node package="com.example.shop">
           <node text=" 甲店 " content-desc="切换门店" class="android.widget.TextView" bounds="[1,2][30,40]"/>
           <node text=" " content-desc=" 规格 " class="Button" bounds="[1,3][10,9]"/>
           <node password="true" text="密码" bounds="[1,2][30,40]"/>
           <node visible-to-user="false"><node text="隐藏" bounds="[1,2][30,40]"/></node>
           <node package="com.other" text="弹窗" bounds="[1,2][30,40]"/>
           <node hint="提示" bounds="[1,2][30,40]"/>
           <node text="空区域" bounds="[1,2][1,2]"/>
           <node text="无坐标"/>
        </node></hierarchy>""")
        self.assertEqual(page.nodes, (
            android.Node("甲店", (1, 2, 30, 40), "TextView"),
            android.Node("规格", (1, 3, 10, 9), "Button"),
        ))
        self.assertTrue(set(page.texts).isdisjoint({"密码", "隐藏", "弹窗"}))
        self.assertNotIn("甲店", repr(page.nodes))
        self.assertNotIn("TextView", repr(page))
        self.assertEqual(android.Screen("app", (), 0).nodes, ())

    def test_only_report_known_markers(self):
        raw = ("开始读取\r\n" + XML + "UI hierchary dumped to: /dev/tty").encode()
        page = android.parse_screen(raw)
        self.assertEqual(page.count, 8)
        self.assertEqual(page.package, "com.example.shop")
        self.assertIn("搜索商品", page.texts)
        self.assertNotIn("密码内容", page.texts)
        self.assertNotIn("13800138000", repr(page))
        report = android.diagnose(page, ["甲店(总仓)", "乙店", "甲店(总仓)", " "])
        self.assertEqual(report["store_matches"], ["甲店(总仓)"])
        self.assertEqual(report["features"], ["搜索", "切店", "购物车", "规格", "加购", "买过"])
        public = json.dumps(report, ensure_ascii=False)
        for text in ("13800138000", "甲街", "密码内容", "快驴"):
            self.assertNotIn(text, public)

    def test_multiple_names_not_interpreted_as_active(self):
        page = android.parse_screen('<hierarchy><node text="甲店" /><node text="乙店"/></hierarchy>')
        report = android.diagnose(page, ["甲店", "乙店"])
        self.assertEqual(report["store_matches"], ["甲店", "乙店"])
        self.assertEqual(report["package"], "")

    def test_bad_xml_does_not_echo_private_text(self):
        for raw in ("", "13800138000", "<hierarchy></hierarchy>", "<hierarchy><node>13800138000</hierarchy>"):
            with self.subTest(raw=raw), self.assertRaises(RuntimeError) as error:
                android.parse_screen(raw)
            self.assertNotIn("13800138000", str(error.exception))


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch("purchase.android.subprocess.run"))
        self.which = self.enterContext(patch("purchase.android.shutil.which", return_value="mock-adb"))

    @staticmethod
    def result(text, code=0):
        return subprocess.CompletedProcess([], code, stdout=text.encode(), stderr=b"private")

    def test_no_dump_when_no_unique_usb(self):
        for reason in (b"no devices", b"device unauthorized", b"more than one device"):
            self.run.reset_mock()
            self.run.return_value = subprocess.CompletedProcess([], 1, stdout=b"", stderr=reason)
            with self.subTest(reason=reason), self.assertRaises(RuntimeError):
                android.screen()
            self.run.assert_called_once()
            self.assertEqual(self.run.call_args.args[0], CHECK)

    def test_no_dump_if_foreground_is_not_exact(self):
        other = FOREGROUND.replace(APP, "com.other")
        for line in ("", other, FOREGROUND.replace(APP, APP+".test"), FOREGROUND.replace(APP, "other."+APP),
                     other + TOP, FOREGROUND.replace("mResumedActivity", "lastResumedActivity")):
            self.run.reset_mock()
            self.run.return_value = self.result(line)
            with self.subTest(line=line), self.assertRaisesRegex(RuntimeError, "前台"):
                android.screen()
            self.run.assert_called_once()

    def test_changed_foreground_or_wrong_window_fails_closed(self):
        for xml, after in ((APP_XML, TOP.replace(APP, "com.other")), (XML, TOP), ("no tty", "")):
            self.run.reset_mock()
            self.run.side_effect = [self.result(FOREGROUND), self.result(xml), self.result(after)]
            with self.subTest(after=after), self.assertRaises(RuntimeError):
                android.screen()
            self.assertEqual(self.run.call_count, 3)

    def test_usb_exec_out_fallback(self):
        self.run.side_effect = list(map(self.result, [TOP, "no tty", TOP, APP_XML, TOP]))
        self.assertEqual(android.screen().count, 8)
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [
            CHECK, DUMP, CHECK, ["mock-adb", "-d", "exec-out", "uiautomator", "dump", "/dev/tty"], CHECK,
        ])

    def test_usb_terminal_success(self):
        self.run.side_effect = list(map(self.result, [FOREGROUND, APP_XML, TOP]))
        self.assertEqual(android.screen().package, APP)
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [CHECK, DUMP, CHECK])

    def test_adb_path_priorities_and_device_inventory(self):
        self.run.return_value = self.result("List of devices attached\na\tdevice\nb\toffline\n")
        with patch.dict(os.environ, {"KUAILV_ADB": "test-path"}):
            self.assertEqual(android.devices(), {"a": "device", "b": "offline"})
            self.which.assert_called_once_with("test-path")
            android.devices("override")
            self.which.assert_called_with("override")

    def test_errors_are_sanitized(self):
        for error in (FileNotFoundError("private"), subprocess.TimeoutExpired("private", 20), self.result("private", 1)):
            self.run.side_effect = [error]
            with self.assertRaises(RuntimeError) as context:
                android.devices()
            self.assertNotIn("private", str(context.exception))

    def test_missing_explicit_executable(self):
        self.which.return_value = None
        with self.assertRaisesRegex(RuntimeError, "adb"):
            android.devices("not-found")
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
