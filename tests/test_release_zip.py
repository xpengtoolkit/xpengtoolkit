#!/usr/bin/env python3
"""The release asset the Marketplace installs (hacs.json ``zip_release``).

    python3 tests/test_release_zip.py

The Marketplace counts downloads on the release *asset* it installs, so once
``hacs.json`` says ``zip_release: true`` every release must attach the ZIP -
and the files have to be at its root: the Marketplace extracts it into
``custom_components/xpeng/``. These tests pin the build, the name and what
must never end up in a public archive.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import tempfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "build_release_zip.py"

spec = importlib.util.spec_from_file_location("build_release_zip", TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

import unittest  # noqa: E402


class ReleaseZipTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

    def test_hacs_json_asks_for_the_zip_asset(self):
        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertIs(hacs.get("zip_release"), True)
        self.assertEqual(hacs.get("filename"), "xpeng.zip")
        self.assertEqual(tool.hacs_asset_name(ROOT / "hacs.json"), "xpeng.zip")

    def test_the_manifest_sits_at_the_root_of_the_zip(self):
        target = tool.build_zip(
            out_dir=self.tmp, version=tool.manifest_version()
        )
        self.assertEqual(target.name, "xpeng.zip")
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["version"], tool.manifest_version())
        self.assertIn("__init__.py", names)
        self.assertIn("const.py", names)
        self.assertIn("www/xpeng-vehicle-card.js", names)
        self.assertIn("translations/en.json", names)
        self.assertTrue(manifest["domain"] == "xpeng")
        # A wrapping folder would extract to custom_components/xpeng/xpeng.
        for name in names:
            self.assertFalse(name.startswith("custom_components/"), name)
            self.assertFalse(name.startswith("xpeng/"), name)
            self.assertFalse(name.startswith("/"), name)
            self.assertNotIn("..", name.split("/"), name)

    def test_local_credentials_and_build_junk_are_never_packed(self):
        package = self.tmp / "pkg"
        (package / "certs").mkdir(parents=True)
        (package / "manifest.json").write_text('{"version": "1.2.3"}', encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "certs" / "README.md").write_text("docs", encoding="utf-8")
        (package / "certs" / "client-key.pem").write_text("secret", encoding="utf-8")
        (package / "certs" / "ca-chain.crt").write_text("secret", encoding="utf-8")
        (package / "xpeng_tokens.json").write_text("{}", encoding="utf-8")
        (package / "xpeng_tenant.json").write_text("{}", encoding="utf-8")
        (package / "__pycache__").mkdir()
        (package / "__pycache__" / "x.cpython-311.pyc").write_text("x", encoding="utf-8")
        (package / "mod.pyc").write_text("x", encoding="utf-8")
        (package / ".DS_Store").write_text("x", encoding="utf-8")

        target = tool.build_zip(out_dir=self.tmp / "out", root=package)
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
        self.assertEqual(
            names, {"manifest.json", "__init__.py", "certs/README.md"}
        )

    def test_the_same_tree_builds_the_same_bytes(self):
        first = tool.build_zip(out_dir=self.tmp / "a", version=tool.manifest_version())
        second = tool.build_zip(out_dir=self.tmp / "b", version=tool.manifest_version())
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_a_tag_that_is_not_the_manifest_is_refused(self):
        with self.assertRaises(ValueError):
            tool.build_zip(out_dir=self.tmp, version="0.0.0-not-this-one")
        self.assertFalse((self.tmp / "xpeng.zip").exists())

    def test_the_cli_reports_the_mismatch_and_writes_nothing(self):
        self.assertEqual(
            tool.main(["--version", "0.0.0-not-this-one", "--out-dir", str(self.tmp)]),
            1,
        )
        self.assertFalse((self.tmp / "xpeng.zip").exists())

    def test_a_hacs_json_without_zip_release_is_refused(self):
        hacs = self.tmp / "hacs.json"
        hacs.write_text('{"name": "Xpengtk"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            tool.build_zip(out_dir=self.tmp, hacs_path=hacs)

    def test_the_archive_stays_inside_the_marketplace_limits(self):
        target = tool.build_zip(
            out_dir=self.tmp, version=tool.manifest_version()
        )
        files = tool.release_files()
        self.assertLessEqual(len(files), tool.MAX_FILES)
        unpacked = sum((tool.PACKAGE_DIR / f).stat().st_size for f in files)
        self.assertLessEqual(unpacked, tool.MAX_UNPACKED_BYTES)
        self.assertLessEqual(target.stat().st_size, tool.MAX_UNPACKED_BYTES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
