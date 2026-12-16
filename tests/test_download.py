from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from purchase import download
from tests.test_orders import WIDE, WIDE_LINE, _fixture


NOW = datetime(2026, 12, 15, 0, 1, 2, tzinfo=timezone(timedelta(hours=8)))
DAY = NOW.date().isoformat()
HEADER = (*WIDE, "订货日期")


def _sheet(identifier, day=DAY):
    row = (identifier, *WIDE_LINE[1:], day)
    return _fixture([HEADER, row, (), row]).getvalue()


def _manifest(*ids, day=DAY):
    return {
        "day": day,
        "pages": [{"file": f"batch-{i}.xlsx", "ids": [identifier]}
                  for i, identifier in enumerate(ids, 1)],
    }


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class DownloadSessionTests(unittest.TestCase):
    def test_reuse_after_empty_result_and_recover_after_exit(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        script = root / "模拟下载器.cjs"
        script.write_text("""
const fs = require('node:fs'), path = require('node:path');
if(process.argv[2] !== '--session') process.exit(1);
let count = 0;
require('node:readline').createInterface({input:process.stdin}).on('line', line => {
  const {day,dir} = JSON.parse(line);
  if(++count === 2) process.exit(1);
  fs.writeFileSync(path.join(dir,'manifest.json'),JSON.stringify({day,pages:[]}));
  console.log('ok');
});
""", encoding="utf-8")
        with patch.object(download, "_SCRIPT", script):
            session = download.DownloadSession()
            self.addCleanup(session.close)
            for message in ["今天暂无未处理订单", "下载器已退出", "今天暂无未处理订单"]:
                with self.assertRaisesRegex(ValueError, message):
                    download.fetch_today(root, session=session)
            proc = session.process
            session.close()
            self.assertIsNotNone(proc.poll())


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())) / "下载 目录"
        self.clock = self.enterContext(patch.object(download, "datetime"))
        self.clock.now.return_value = NOW
        self.run = self.enterContext(patch.object(download.subprocess, "run"))

    def simulate(self, doc, *files, error=None, code=0):
        def fake(args, **kwargs):
            directory = Path(args[3])
            if doc is not None:
                (directory / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
            for i, data in enumerate(files, 1):
                (directory / f"batch-{i}.xlsx").write_bytes(data)
            if error:
                (directory / "error.txt").write_text(error, encoding="utf-8")
            return subprocess.CompletedProcess(args, code)
        self.run.side_effect = fake

    def test_one_page_unchanged_safe_arguments_local_day_and_unique_name(self):
        data = _sheet("0001")
        self.simulate(_manifest("0001"), data)
        path = download.fetch_today(self.folder)
        self.assertEqual(path.name, "餐企订单-2026-12-15-000102.xlsx")
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual([x.row for x in download.load_batch(path)], [2, 4])
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][:3], [
            "node", str(Path(download.__file__).resolve().parents[1] / "edi.cjs"), DAY,
        ])
        self.assertEqual(kwargs["timeout"], 600)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(self.clock.now.call_args.args[0].utcoffset(None), timedelta(hours=8))
        self.assertFalse(Path(args[0][3]).exists())
        self.simulate(_manifest("0002"), _sheet("0002"))
        again = download.fetch_today(self.folder)
        self.assertNotEqual(again, path)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_paged_zip_round_trip_no_extraction_distinct_rows(self):
        doc = _manifest("001", "002")
        files = (_sheet("001"), _sheet("002"))
        self.simulate(doc, *files)
        path = download.fetch_today(self.folder)
        self.assertEqual(path.name, "餐企订单-2026-12-15-000102.zip")
        with ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "batch-1.xlsx", "batch-2.xlsx"})
            self.assertEqual(json.loads(archive.read("manifest.json")), doc)
            self.assertEqual(archive.read("batch-2.xlsx"), files[1])
        rows = download.load_batch(path)
        self.assertEqual([line.row for line in rows], [2, 3, 4, 5])
        self.assertEqual([line.order_id for line in rows], ["001", "001", "002", "002"])
        self.assertEqual(list(self.folder.iterdir()), [path])

    def test_empty_selection_never_falls_back_to_old_files(self):
        self.folder.mkdir()
        old = self.folder / "餐企订单-2026-12-14-123000.xlsx"
        old.write_bytes(_sheet("001", "2026-12-14"))
        self.simulate(_manifest())
        with self.assertRaisesRegex(ValueError, "今天暂无未处理订单"):
            download.fetch_today(self.folder)
        self.assertEqual(list(self.folder.iterdir()), [old])

    def test_invalid_or_incomplete_pages_never_saved(self):
        one, two = _sheet("01"), _sheet("02")
        bad = _manifest("01")
        bad["pages"][0]["file"] = "../batch-1.xlsx"
        for doc, files, message in [
            (None, (), "未收到完整"),
            ({"day": DAY}, (), "清单格式"),
            (bad, (one,), "文件名"),
            (_manifest("01", day="2026-12-14"), (one,), "日期"),
            (_manifest("01"), (_sheet("01", "2026-12-14"),), "订货日期"),
            (_manifest("01", "02"), (one,), "页数"),
            (_manifest("01"), (one, two), "页数"),
            (_manifest("01", "02"), (one, one), "缺少"),
            (_manifest("01", "01"), (one, one), "不同页面"),
            (_manifest("01", "02"), (one, b"bad"), "读取失败"),
        ]:
            self.simulate(doc, *files)
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                download.fetch_today(self.folder)
            self.assertFalse(self.folder.exists())

    def test_download_failure_safe_messages_and_timeout(self):
        self.simulate(None, error="请在浏览器中登录", code=1)
        with self.assertRaisesRegex(ValueError, "请在浏览器中登录"):
            download.fetch_today(self.folder)
        self.simulate(None, error="网页错误 https://example.invalid/隐私信息", code=1)
        with self.assertRaisesRegex(ValueError, "下载失败") as info:
            download.fetch_today(self.folder)
        self.assertNotIn("隐私", str(info.exception))
        self.run.side_effect = subprocess.TimeoutExpired("node", 600)
        with self.assertRaisesRegex(ValueError, "超时"):
            download.fetch_today(self.folder)
        self.run.side_effect = FileNotFoundError()
        with self.assertRaisesRegex(ValueError, "启动下载器"):
            download.fetch_today(self.folder)
        self.assertFalse(self.folder.exists())

    def test_cross_midnight_is_not_saved(self):
        self.simulate(_manifest("01"), _sheet("01"))
        self.clock.now.side_effect = [NOW, NOW + timedelta(days=1)]
        with self.assertRaisesRegex(ValueError, "跨日"):
            download.fetch_today(self.folder)
        self.assertFalse(self.folder.exists())

    def test_zip_revalidation_catches_removed_pages_cross_page_duplicates_and_extra_files(self):
        self.folder.mkdir()
        path = self.folder / "分页.zip"
        for doc, ids, message in [
            (_manifest("01", "02"), ["01"], "清单不一致"),
            (_manifest("01"), ["01", "02"], "清单不一致"),
            (_manifest("01", "02"), ["01", "03"], "缺少"),
            (_manifest("01", "01"), ["01", "01"], "不同页面"),
        ]:
            with ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", json.dumps(doc))
                for i, identifier in enumerate(ids, 1):
                    archive.writestr(f"batch-{i}.xlsx", _sheet(identifier))
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                download.load_batch(path)
        self.run.assert_not_called()

    def test_interrupted_write_removes_temporary_file(self):
        self.simulate(_manifest("01", "02"), _sheet("01"), _sheet("02"))
        with patch.object(ZipFile, "writestr", side_effect=OSError("磁盘已满")):
            with self.assertRaisesRegex(ValueError, "保存失败"):
                download.fetch_today(self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])
