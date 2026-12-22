# -*- coding: utf-8 -*-
"""金字塔行情探测脚本（``scripts/probe_pyramid.py``）的只读 / 稳定性 / 脱敏用例。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "probe_pyramid.py"

SECRETS = ("topsecret-777", "tkn-abc-999", "88886666")


def run_probe(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(PROBE), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def make_tree(base: Path) -> Path:
    """造一棵尽量像金字塔安装目录的假树（不含任何真实数据）。"""
    root = base / "Weisoft Stock(x64)XD"
    files = {
        "python312.dll": "MZ",
        "PyramidApi.dll": "MZ",
        "DLLs/_sqlite3.pyd": "MZ",
        "DLLs/api-ms-win-core-file.dll": "MZ",
        "Lib/site-packages/demo_pkg/__init__.py": "VALUE = 1\n",
        "Lib/site-packages/numpy/__init__.py": "",
        "demo/example_quote.py": (
            "# -*- coding: utf-8 -*-\n"
            "import demo_pkg\n"
            "ACCOUNT = '88886666'\n"
            "password = 'topsecret-777'\n"
            "token = 'tkn-abc-999'\n"
            "print('quote demo')\n"
        ),
        "doc/help/quote_api.txt": "行情接口说明\n调用方式: unknown\n",
        "config/quote.ini": (
            "[quote]\n"
            "enable=1\n"
            "account=88886666\n"
            "password=topsecret-777\n"
            "refresh_seconds=3\n"
            "export_dir=D:\\export\n"
        ),
        "config/app.xml": (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<config><market><quote_export>1</quote_export>"
            "<token>tkn-abc-999</token></market></config>\n"
        ),
        "userdata/vipdoc/sh/lday/sh600000.day": "x" * 32,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


class ProbePyramidTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = make_tree(self.base)
        self.out = self.base / "logs"
        self.json_path = self.out / "pyramid_probe.json"
        self.text_path = self.out / "pyramid_probe.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self):
        result = run_probe("--root", str(self.root), "--out", str(self.out))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(self.json_path.read_text(encoding="utf-8"))

    def _snapshot(self):
        return sorted(
            (str(path.relative_to(self.root)), path.stat().st_size)
            for path in self.root.rglob("*")
            if path.is_file()
        )

    def test_report_structure(self):
        report = self._run()
        self.assertEqual(report["schema"], "juejintdx.pyramid_probe/1")
        self.assertTrue(report["root"]["exists"])
        self.assertTrue(report["root"]["readable"])
        self.assertTrue(report["python"]["embedded"])
        self.assertIn("DLLs/_sqlite3.pyd", report["python"]["sqlite3"]["pyd"])
        self.assertEqual(report["verdict"]["sidecar_python"], "possible")
        self.assertEqual(report["verdict"]["config_on_keys"], 2)
        self.assertIn("numpy", report["python"]["top_level"]["site_packages"]["modules"])

        items = {item["rel"]: item for item in report["suspicious"]["items"]}
        self.assertIn("PyramidApi.dll", items)
        self.assertIn("DLLs/_sqlite3.pyd", items)
        self.assertEqual(items["PyramidApi.dll"]["keywords"], ["pyramid", "api"])

        config_keys = {
            key["key"]: key["state"]
            for item in report["config_scan"]["files"]
            for key in item["keys"]
        }
        self.assertEqual(config_keys.get("quote.enable"), "on")
        self.assertEqual(config_keys.get("quote.refresh_seconds"), "numeric")
        self.assertEqual(config_keys.get("quote.export_dir"), "configured")
        self.assertNotIn("quote.account", config_keys)
        self.assertNotIn("quote.password", config_keys)
        self.assertEqual(report["config_scan"]["skipped_sensitive_keys"], 2)

    def test_report_is_readable_text(self):
        self._run()
        text = self.text_path.read_text(encoding="utf-8-sig")
        for title in ("一、自动判定结论", "二、目录结构", "三、可疑文件", "四、内嵌 Python", "五、示例", "六、行情相关配置", "七、待确认"):
            self.assertIn(title, text)
        self.assertIn("demo/example_quote.py", text)
        self.assertIn("quote.enable = on", text)

    def test_credentials_never_written(self):
        self._run()
        for path in (self.json_path, self.text_path):
            blob = path.read_text(encoding="utf-8-sig").lower()
            for secret in SECRETS:
                self.assertNotIn(secret, blob, "%s 泄露了凭据 %s" % (path.name, secret))
        text = self.text_path.read_text(encoding="utf-8-sig")
        self.assertIn("***（已省略）", text)

    def test_probed_directory_is_untouched(self):
        before = self._snapshot()
        self._run()
        after = self._snapshot()
        self.assertEqual(before, after)

    def test_fingerprint_stable_between_runs(self):
        first = self._run()
        second = self._run()
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        volatile = ("generated_at", "duration_ms")
        stripped_first = {key: value for key, value in first.items() if key not in volatile}
        stripped_second = {key: value for key, value in second.items() if key not in volatile}
        self.assertEqual(
            json.dumps(stripped_first, ensure_ascii=False, sort_keys=True),
            json.dumps(stripped_second, ensure_ascii=False, sort_keys=True),
        )

    def test_gbk_config_is_decoded(self):
        # 真机上 *.ini 多为 GBK，不能被当成 UTF-16 或乱码
        (self.root / "config" / "gbk.ini").write_bytes("[行情]\n数据源=1\nquote_enable=0\n".encode("gbk"))
        report = self._run()
        keys = {
            key["key"]: key["state"]
            for item in report["config_scan"]["files"]
            for key in item["keys"]
        }
        self.assertEqual(keys.get("行情.数据源"), "on")
        self.assertEqual(keys.get("行情.quote_enable"), "off")

    def test_refuses_report_dir_inside_probed_root(self):
        target = self.root / "logs"
        result = run_probe("--root", str(self.root), "--out", str(target))
        self.assertEqual(result.returncode, 2)
        self.assertIn("不能位于被探测目录内", result.stderr)
        self.assertFalse(target.exists())

    def test_missing_root_still_writes_report(self):
        missing = self.base / "not-installed"
        result = run_probe("--root", str(missing), "--out", str(self.out))
        self.assertEqual(result.returncode, 1)
        report = json.loads(self.json_path.read_text(encoding="utf-8"))
        self.assertFalse(report["root"]["exists"])
        self.assertEqual(report["findings"][0]["id"], "root_missing")
        self.assertFalse(report["python"]["embedded"])

    def test_depth_argument_limits_tree(self):
        report = self._run()
        root_node = report["tree"][0]
        self.assertEqual(root_node["depth"], 0)
        for child in root_node["children"]:
            self.assertEqual(child["depth"], 1)
            for grand in child["children"]:
                self.assertEqual(grand["depth"], 2)
        self.assertGreaterEqual(report["limits"]["tree_depth"], 2)


if __name__ == "__main__":
    unittest.main()
