"""Tests for tools/notices.py and tools/check_notices_open.py. Run:
python -m unittest discover -s tools -p "test_*.py"
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_notices_open as co  # noqa: E402
import notices as nt  # noqa: E402


def bom(*pairs):
    return {"components": [{"name": n, "version": v} for n, v in pairs]}


class Markers(unittest.TestCase):
    def test_marker(self):
        self.assertTrue(nt.marker_applies("", "linux"))
        self.assertTrue(nt.marker_applies("sys_platform == 'win32'", "win32"))
        self.assertFalse(nt.marker_applies("sys_platform == 'win32'", "linux"))
        self.assertTrue(nt.marker_applies("sys_platform != 'win32'", "linux"))

    def test_unknown_marker_fails_closed(self):
        with self.assertRaises(ValueError):
            nt.marker_applies("python_version < '3.13'", "linux")


class SbomPerPlatform(unittest.TestCase):
    """Fake requirements and notices; compares both ways per platform."""

    def run_check(self, sbom, platform, table_extra=()):
        reqs = {("a", "1", ""), ("winonly", "2", "sys_platform == 'win32'")}
        rows = [("Python", "a", "1", "")] + list(table_extra)
        rows.append(("Python", "winonly", "2", "sys_platform == 'win32'"))
        text = "\n".join(f"| {k} | {n} | {v} | MIT | | {m} |" for k, n, v, m in rows)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "N.md"
            path.write_text(text, encoding="utf-8")
            with mock.patch.object(nt, "NOTICES", path), \
                 mock.patch.object(nt, "requirement_rows", return_value=reqs), \
                 mock.patch.object(nt, "VENDORED", Path(tmp) / "v.json"):
                (Path(tmp) / "v.json").write_text('{"components": []}', encoding="utf-8")
                return nt.check(sbom, platform)

    def test_linux_sbom_without_windows_package_passes(self):
        self.assertEqual(self.run_check(bom(("a", "1")), "linux"), [])

    def test_windows_package_on_linux_fails(self):
        out = self.run_check(bom(("a", "1"), ("winonly", "2")), "linux")
        self.assertTrue(any("not required on linux" in p for p in out), out)

    def test_windows_package_missing_on_windows_fails(self):
        out = self.run_check(bom(("a", "1")), "win32")
        self.assertTrue(any("lacks a package required on win32" in p for p in out), out)

    def test_windows_sbom_passes_on_windows(self):
        self.assertEqual(self.run_check(bom(("a", "1"), ("winonly", "2")), "win32"), [])

    def test_extra_row_in_notices_fails(self):
        out = self.run_check(bom(("a", "1")), "linux", [("Python", "ghost", "9", "")])
        self.assertTrue(any("not pinned" in p for p in out), out)

    def test_version_drift_fails(self):
        out = self.run_check(bom(("a", "2")), "linux")
        self.assertTrue(out)


class CommandLine(unittest.TestCase):
    def test_check_rejects_several_sboms(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.json"
            a.write_text('{"components": []}', encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                nt.main(["--check", str(a), str(a)])
            self.assertEqual(cm.exception.code, 2)

    def test_write_needs_every_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.json"
            a.write_text('{"components": []}', encoding="utf-8")
            with mock.patch.object(nt, "requirement_rows", return_value={("winonly", "2", "m")}):
                with self.assertRaises(SystemExit) as cm:
                    nt.main(["--write", str(a)])
            self.assertIn("one SBOM per platform", str(cm.exception.code))


class OpenItems(unittest.TestCase):
    def test_open_line_found(self):
        text = "fine\n* OPEN: numpy libquadmath: GCC version\n"
        self.assertEqual(co.open_items(text), [(2, "* OPEN: numpy libquadmath: GCC version")])

    def test_clean_text(self):
        self.assertEqual(co.open_items("all proven\nopened door\n"), [])

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.md"
            bad.write_text("OPEN: x: y\n", encoding="utf-8")
            good = Path(tmp) / "good.md"
            good.write_text("nothing open\n", encoding="utf-8")
            self.assertEqual(co.main([str(bad)]), 1)
            self.assertEqual(co.main([str(good)]), 0)


if __name__ == "__main__":
    unittest.main()
