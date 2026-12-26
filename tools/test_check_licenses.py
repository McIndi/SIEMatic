"""Tests for tools/check_licenses.py. Run: python -m unittest tools.test_check_licenses

Uses fake package metadata only. Nothing is installed or downloaded.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_licenses as cl  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class _Meta(dict):
    def get_all(self, key):
        return self.get(key + "_all")


class _Dist:
    def __init__(self, name, version, files=(), **fields):
        self.version = version
        self.files = list(files)
        self.metadata = _Meta(Name=name, **fields)


def problems(name, version, notices="", files=(), **fields):
    return cl.check_distributions([_Dist(name, version, files, **fields)], notices)


class AllowList(unittest.TestCase):
    def test_permissive_passes(self):
        for lic in ("MIT", "BSD-3-Clause", "Apache-2.0", "ISC", "ZPL-2.1", "BSD-3-Clause AND TCL", "BlueOak-1.0.0", "OLDAP-2.8",
                    "Apache-2.0 OR BSD-3-Clause", "MIT AND (ISC OR Zlib)"):
            self.assertEqual(problems("ok", "1", **{"License-Expression": lic}), [], lic)

    def test_blocked_fail(self):
        for lic in ("GPL-3.0-only", "AGPL-3.0-or-later", "SSPL-1.0", "EUPL-1.2",
                    "CC-BY-SA-4.0", "CC-BY-NC-4.0", "CC-BY-ND-4.0",
                    "LicenseRef-commercial", "MIT AND GPL-2.0-only"):
            self.assertTrue(problems("bad", "1", **{"License-Expression": lic}), lic)

    def test_lgpl_and_mpl_need_review(self):
        for lic in ("LGPL-3.0-only", "LGPL-2.1-or-later", "MPL-2.0"):
            self.assertTrue(problems("x", "1", **{"License-Expression": lic}), lic)

    def test_lgpl_bundling_package_needs_entry_for_exact_version(self):
        fields = {"License-Expression": "BSD-3-Clause"}
        rec = ["lib.libs/libquadmath.so"]
        notices = "### lib\n"
        self.assertEqual(problems("lib", "1", notices, rec, **fields), [])  # rule is on the entry, not the metadata
        for name, ver in (("numpy", "2.5.2"), ("psycopg-binary", "3.3.5")):
            self.assertIn((name, ver), cl.REVIEWED_PACKAGES)
            self.assertIn("LGPL", cl.REVIEWED_PACKAGES[(name, ver)])
            self.assertNotIn((name, "0.0.1"), cl.REVIEWED_PACKAGES)

    def test_no_review_entries_for_ruled_permissive(self):
        for key in (("ujson", "6.0.0"),):
            self.assertNotIn(key, cl.REVIEWED_PACKAGES)

    def test_no_metadata_fails(self):
        self.assertTrue(problems("nolic", "1"))
        self.assertTrue(problems("nolic", "1", License="UNKNOWN"))

    def test_review_is_by_exact_version(self):
        fields = {"License-Expression": "LGPL-3.0-only"}
        cl.REVIEWED_PACKAGES[("fake-lgpl", "1.0")] = "test"
        try:
            self.assertEqual(problems("fake-lgpl", "1.0", **fields), [])
            self.assertTrue(problems("fake-lgpl", "1.1", **fields))
        finally:
            del cl.REVIEWED_PACKAGES[("fake-lgpl", "1.0")]

    def test_dual_licence_with_disallowed_side_needs_review(self):
        fields = {"License-Expression": "MIT OR GPL-3.0-or-later"}
        self.assertTrue(problems("dual", "1.0", **fields))
        cl.REVIEWED_PACKAGES[("dual", "1.0")] = "used under MIT"
        try:
            self.assertEqual(problems("dual", "1.0", **fields), [])
            self.assertTrue(problems("dual", "1.1", **fields))
        finally:
            del cl.REVIEWED_PACKAGES[("dual", "1.0")]
        self.assertTrue(problems("dual2", "1", **{"License-Expression": "GPL-3.0-only OR LicenseRef-x"}))


class BundledLibraries(unittest.TestCase):
    FIELDS = {"License-Expression": "BSD-3-Clause"}
    RECORD = ["fake/__init__.py", "fake.libs/libfoo-1a2b.so.1", "fake-1.0.dist-info/METADATA"]

    def test_libs_folder_needs_notices_section(self):
        self.assertTrue(problems("fake", "1.0", files=self.RECORD, **self.FIELDS))
        self.assertTrue(problems("fake", "1.0", notices="mentions fake in prose",
                                 files=self.RECORD, **self.FIELDS))

    def test_named_section_passes(self):
        self.assertEqual(problems("fake", "1.0", notices="### fake\n\n* libfoo: MIT\n",
                                  files=self.RECORD, **self.FIELDS), [])

    def test_dylibs_and_windows_paths(self):
        rec = ["fake\\x.py", "fake.dylibs\\libbar.dylib"]
        self.assertTrue(problems("fake", "1.0", files=rec, **self.FIELDS))

    def test_nested_libs_and_dylibs_folders(self):
        for rec in (["fake/.dylibs/libbar.dylib"], ["fake/sub/fake.libs/libbar.so"],
                    ["fake\\.dylibs\\libbar.dylib"]):
            self.assertTrue(problems("fake", "1.0", files=rec, **self.FIELDS), rec)
        self.assertEqual(problems("fake", "1.0", notices="### fake\n",
                                  files=["fake/.dylibs/libbar.dylib"], **self.FIELDS), [])

    def test_file_named_like_libs_is_not_a_folder(self):
        self.assertEqual(problems("plain", "1.0", files=["plain/data.libs"], **self.FIELDS), [])

    def test_no_libs_folder_needs_nothing(self):
        self.assertEqual(problems("plain", "1.0", files=["plain/a.py"], **self.FIELDS), [])

    def test_static_bundle_listed_by_name(self):
        self.assertTrue(problems("cryptography", "1", **self.FIELDS))
        self.assertEqual(problems("cryptography", "1", notices="### cryptography\n", **self.FIELDS), [])


class Vendored(unittest.TestCase):
    def _run(self, mutate):
        bom = json.loads((ROOT / "sbom" / "vendored.cdx.json").read_text(encoding="utf-8"))
        mutate(bom)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v.json"
            path.write_text(json.dumps(bom), encoding="utf-8")
            return cl.check_vendored(path, ROOT / "tools" / "vendor_manifest.json")

    def test_real_file_passes(self):
        self.assertEqual(self._run(lambda b: None), [])

    def test_blocked_licence_fails(self):
        def blocked(b):
            b["components"][0]["licenses"] = [{"license": {"id": "GPL-3.0-only"}}]
        self.assertTrue(self._run(blocked))

    def test_version_drift_fails(self):
        def drift(b):
            b["components"][0]["version"] = "0.0.0"
        self.assertTrue(self._run(drift))


if __name__ == "__main__":
    unittest.main()
