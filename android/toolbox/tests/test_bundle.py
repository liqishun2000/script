import hashlib
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from android.toolbox.bundle_runtime import BundleError, cached_adb, checked_path, read_manifest, verify_files
from android.toolbox.services import Preferences, Tools


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="toolbox bundle ")
        self.root = Path(self.temporary.name)
        self.runtime = self.root / "bundle/runtime"
        self.platform = self.runtime / "platform-tools"
        self.platform.mkdir(parents=True)
        self.user = self.root / "用户 数据"
        self.component = self.make_component(b"fake adb")

    def tearDown(self):
        self.temporary.cleanup()

    def make_component(self, binary):
        (self.platform / "adb.exe").write_bytes(binary)
        (self.platform / "AdbWinApi.dll").write_bytes(b"fake dll")
        files = [{"path": path.relative_to(self.runtime).as_posix(), "size": path.stat().st_size,
                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in sorted(self.platform.iterdir())]
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        return {"version": "test", "fingerprint": fingerprint, "files": files}

    def test_atomic_cache_survives_extraction_cleanup_and_reuses_version(self):
        first = cached_adb(self.runtime, self.user, self.component)
        self.assertTrue(first.is_relative_to(self.user))
        modified = first.stat().st_mtime_ns
        for source in self.platform.iterdir():
            source.unlink()
        second = cached_adb(self.runtime, self.user, self.component)
        self.assertEqual(first, second)
        self.assertEqual(second.read_bytes(), b"fake adb")
        self.assertEqual(second.stat().st_mtime_ns, modified)

    def test_simultaneous_launches_publish_one_complete_cache(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            paths = list(executor.map(lambda _: cached_adb(self.runtime, self.user, self.component), range(4)))
        self.assertEqual(len(set(paths)), 1)
        self.assertTrue(verify_files(paths[0].parent.parent, self.component["files"]))
        self.assertEqual(len(list((self.user / "runtime").iterdir())), 1)

    def test_damaged_source_never_publishes_partial_cache(self):
        (self.platform / "AdbWinApi.dll").write_bytes(b"damaged")
        with self.assertRaisesRegex(BundleError, "校验失败"):
            cached_adb(self.runtime, self.user, self.component)
        self.assertEqual(list((self.user / "runtime").iterdir()), [])

    def test_damaged_cache_is_reported_without_deleting_files(self):
        path = cached_adb(self.runtime, self.user, self.component)
        path.write_bytes(b"damaged")
        with self.assertRaisesRegex(BundleError, "缓存文件损坏"):
            cached_adb(self.runtime, self.user, self.component)
        self.assertEqual(path.read_bytes(), b"damaged")

    def test_version_change_keeps_existing_cache(self):
        old = cached_adb(self.runtime, self.user, self.component)
        new_component = self.make_component(b"new adb version")
        new = cached_adb(self.runtime, self.user, new_component)
        self.assertNotEqual(old, new)
        self.assertEqual(old.read_bytes(), b"fake adb")
        self.assertEqual(new.read_bytes(), b"new adb version")

    def test_unwritable_cache_has_context_and_no_final_directory(self):
        with patch("android.toolbox.bundle_runtime.shutil.copytree", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(BundleError, "用户目录可写"):
                cached_adb(self.runtime, self.user, self.component)
        self.assertEqual(list((self.user / "runtime").iterdir()), [])

    def test_manifest_paths_cannot_escape_runtime(self):
        for invalid in ("../outside", "C:/outside", "folder\\outside", "/outside"):
            with self.subTest(invalid=invalid), self.assertRaises(BundleError):
                checked_path(self.runtime, invalid)
        self.assertEqual(checked_path(self.runtime, "platform-tools/adb.exe"), self.platform / "adb.exe")

    def test_frozen_tools_use_cache_and_keep_explicit_override(self):
        manifest = {"format": 1, "components": {"platform-tools": self.component}}
        (self.runtime / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        preferences = Preferences(self.user)
        custom = self.root / "custom adb.exe"
        custom.write_bytes(b"custom")
        with patch.object(sys, "_MEIPASS", str(self.runtime.parent), create=True), \
                patch.object(sys, "frozen", True, create=True):
            tools = Tools(preferences)
            first = tools.snapshot()["adb"]
            self.assertTrue(Path(first).is_relative_to(self.user / "runtime"))
            preferences.set("tools/adb", str(custom))
            self.assertEqual(tools.snapshot()["adb"], str(custom))
            self.assertTrue(Path(first).is_file())

    def test_missing_or_invalid_frozen_manifest_is_an_actionable_error(self):
        with patch.object(sys, "frozen", True, create=True):
            with self.assertRaisesRegex(BundleError, "清单缺失"):
                read_manifest(self.runtime)
            (self.runtime / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(BundleError, "无法读取"):
                read_manifest(self.runtime)


if __name__ == "__main__":
    unittest.main()
