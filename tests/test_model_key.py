"""只使用临时目录、模拟密钥和当前测试进程的本地 DPAPI。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from purchase import model_key


class ModelKeyTests(TestCase):
    key = "fixture-deepseek-only-123"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "test-account"
        self.path = self.root / "deepseek-key.dpapi"

    def test_empty_read_and_clear_do_not_create_store(self):
        self.assertEqual(model_key.load(self.root), "")
        model_key.clear(self.root)
        self.assertFalse(self.root.exists())

    @skipUnless(model_key.windows_supported(), "Windows DPAPI")
    def test_current_user_round_trip_replace_and_clear(self):
        model_key.save(self.root, self.key)
        first = self.path.read_bytes()
        self.assertNotIn(self.key.encode(), first)
        self.assertEqual(model_key.load(self.root), self.key)
        other = "fixture-second-value"
        model_key.save(self.root, other)
        self.assertNotEqual(first, self.path.read_bytes())
        self.assertNotIn(other.encode(), self.path.read_bytes())
        self.assertEqual(model_key.load(self.root), other)
        unrelated = self.root / "other.dat"
        unrelated.write_bytes(b"untouched")
        model_key.clear(self.root)
        model_key.clear(self.root)
        self.assertEqual(model_key.load(self.root), "")
        self.assertEqual(list(self.root.iterdir()), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b"untouched")

    def test_unsupported_platform_never_stores_plaintext(self):
        with patch.object(model_key, "windows_supported", return_value=False):
            with self.assertRaises(ValueError):
                model_key.save(self.root, self.key)
            self.assertFalse(self.root.exists())
            self.root.mkdir()
            self.path.write_bytes(b"opaque")
            with self.assertRaises(ValueError):
                model_key.load(self.root)
            self.assertEqual(self.path.read_bytes(), b"opaque")

    def test_corrupt_store_is_never_overwritten_on_read(self):
        self.root.mkdir()
        for payload in (b"", b"invalid-dpapi", b"x" * 20000):
            with self.subTest(size=len(payload)):
                self.path.write_bytes(payload)
                with self.assertRaises(ValueError) as error:
                    model_key.load(self.root)
                self.assertNotIn("invalid-dpapi", str(error.exception))
                self.assertEqual(self.path.read_bytes(), payload)

    def test_invalid_input_and_failed_protection_leave_old_file(self):
        self.root.mkdir()
        self.path.write_bytes(b"old")
        with patch.object(model_key, "windows_supported", return_value=True):
            for bad in ("", "too short", 123, self.key + "\n", "a" * 201):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    model_key.save(self.root, bad)
            for failure in ([OSError(self.key)], [self.key.encode()], [b"ciphertext", b"wrong-key"]):
                with patch.object(model_key, "_dpapi", side_effect=failure):
                    with self.assertRaises(ValueError) as error:
                        model_key.save(self.root, self.key)
                    self.assertNotIn(self.key, str(error.exception))
                    self.assertEqual(self.path.read_bytes(), b"old")
                    self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_failed_replace_keeps_old_file_and_cleans_temp(self):
        self.root.mkdir()
        self.path.write_bytes(b"old")
        with patch.object(model_key, "windows_supported", return_value=True), \
             patch.object(model_key, "_dpapi", side_effect=[b"ciphertext", self.key.encode()]), \
             patch.object(model_key.os, "replace", side_effect=PermissionError(self.key)) as replace:
            with self.assertRaises(ValueError) as error:
                model_key.save(self.root, self.key)
            replace.assert_called_once()
        self.assertNotIn(self.key, str(error.exception))
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_clear_failure_is_sanitized(self):
        self.root.mkdir()
        self.path.write_bytes(b"old")
        with patch.object(Path, "unlink", side_effect=PermissionError(self.key)):
            with self.assertRaises(ValueError) as error:
                model_key.clear(self.root)
        self.assertNotIn(self.key, str(error.exception))
        self.assertEqual(self.path.read_bytes(), b"old")
