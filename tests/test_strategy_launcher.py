# -*- coding: utf-8 -*-
"""strategy_launcher 的运行时检查回归：gm 没有 __version__ 也必须判 PASS。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "strategy_launcher.py"
VENDOR = ROOT / "vendor"


def load_launcher():
    spec = importlib.util.spec_from_file_location("strategy_launcher_under_test", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CheckRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "main.py").write_text("STRATEGY_ID = 'x'\n", encoding="utf-8")
        self._old_pythonpath = os.environ.get("PYTHONPATH")

    def tearDown(self):
        if self._old_pythonpath is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = self._old_pythonpath
        self.tmp.cleanup()

    def _fake_gm(self, body):
        fake = self.base / "fakepkgs"
        (fake / "gm").mkdir(parents=True)
        (fake / "gm" / "__init__.py").write_text(body, encoding="utf-8")
        (fake / "gm" / "api.py").write_text("VALUE = 1\n", encoding="utf-8")
        parts = [str(fake)]
        if VENDOR.is_dir():
            parts.append(str(VENDOR))
        if self._old_pythonpath:
            parts.append(self._old_pythonpath)
        os.environ["PYTHONPATH"] = os.pathsep.join(parts)

    def _run(self, base):
        launcher = load_launcher()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = launcher.check_runtime(base)
        return code, out.getvalue()

    def test_gm_without_version_attribute_passes(self):
        # 真实 gm 包没有 __version__：曾经因此 AttributeError 被判成 import 失败
        self._fake_gm("VALUE = 1\n")
        code, output = self._run(self.base)
        self.assertEqual(code, 0, output)
        self.assertIn("gm unknown", output)
        self.assertIn("protobuf", output)

    def test_gm_import_error_blocks(self):
        self._fake_gm("raise ImportError('boom')\n")
        code, output = self._run(self.base)
        self.assertEqual(code, 4, output)
        self.assertIn("无法 import gm", output)


if __name__ == "__main__":
    unittest.main()
