"""Write or check THIRD_PARTY_NOTICES.md.

    python tools/notices.py --write sbom/siematic-python.cdx.json
    python tools/notices.py --check [sbom/siematic-python.cdx.json]

The package table comes from the Python SBOM and sbom/vendored.cdx.json. The
check passes only when the table lists exactly the packages pinned in
requirements.txt plus the vendored components, and every component of a
given SBOM. It does not need the SBOM tools: pass an SBOM file to compare it.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_licenses  # noqa: E402

NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
VENDORED = ROOT / "sbom" / "vendored.cdx.json"
REQUIREMENTS = ROOT / "requirements.txt"

# Dual licences: the licence we use the package under.
USED_UNDER = {
    "python-dateutil": "BSD-3-Clause",
    "jszip": "MIT",
}

HEADER = """# Third-party notices

## Product licence

SIEMatic is licensed under the Business Source License 1.1. See `LICENSE`.
The Licensor is McIndi.

## Software bill of materials

Each release carries CycloneDX 1.6 JSON files: `siematic-python.cdx.json`
(Python packages) and `vendored.cdx.json` (front-end files committed under
`static/vendor`). The tables below list the same components. Build and check
instructions are in `sbom/README.md`.

This file is checked against `requirements.txt` and `sbom/vendored.cdx.json`
by `python tools/notices.py --check`. Do not edit the tables by hand: run
`python tools/notices.py --write <python sbom>`.

## Licence terms that need attention

* Apache-2.0 components are redistributed unmodified. None of them ships a
  NOTICE file that needs repeating here beyond the copyright lines in the
  package metadata, which stay in the installed packages.
* LGPL-3.0-only: `psycopg` and `psycopg-binary` stay separate pip packages.
  They are not modified or copied into SIEMatic code, so a user can replace
  them. Source: https://github.com/psycopg/psycopg. Licence text:
  https://www.gnu.org/licenses/lgpl-3.0.txt and the `licenses` folder inside
  each installed package. `psycopg-binary` also bundles libpq (PostgreSQL
  licence) and OpenSSL (Apache-2.0).
* MPL-2.0: `certifi` and `mozilla-django-oidc` are used unmodified. Source:
  https://github.com/certifi/python-certifi and
  https://github.com/mozilla/mozilla-django-oidc. Changes to MPL files, if
  ever made, must be published.
* Fonts: `pdfmake` `vfs_fonts.js` embeds Roboto (Apache-2.0), unmodified.

## Bundled shared libraries

These wheels carry other projects' libraries. `tools/check_licenses.py` fails
if a wheel with a `*.libs` or `*.dylibs` folder has no section here. Library
names and versions differ per platform; the lists cover the Linux wheel (the
container image) and the Windows wheel. Licence texts are in `sbom/licenses`
and ship with each release next to this file.

### numpy

* `libscipy_openblas64_` (OpenBLAS and LAPACK): BSD-3-Clause and BSD-3-Clause-Open-MPI.
* `libgfortran` (Linux): GPL-3.0-or-later WITH GCC Runtime Library Exception 3.1.
  Allowed for closed builds because of the exception. Texts:
  `licenses/gpl-3.0.txt` and `licenses/gcc-runtime-exception-3.1.txt`.
* `libquadmath` (Linux): LGPL-2.1-or-later. A separate shared library in
  `numpy.libs`, unmodified and replaceable. Text: `licenses/lgpl-2.1.txt`.
  Source: https://gcc.gnu.org/git/?p=gcc.git;a=tree;f=libquadmath (the GCC
  release that built the wheel is named in the numpy source distribution).
* `msvcp140` (Windows): Microsoft Visual C++ Redistributable, Microsoft Software License Terms.
  Shipped only as the unmodified file inside the wheel, never alone.

### pandas

* `msvcp140` (Windows): Microsoft Visual C++ Redistributable, Microsoft Software License Terms.
  Shipped only as the unmodified file inside the wheel, never alone.

### psycopg-binary

* `libpq`: PostgreSQL licence.
* `libssl`, `libcrypto` (OpenSSL 3): Apache-2.0.
* `libldap`, `liblber` (Linux): OLDAP-2.8 (OpenLDAP Public License 2.8, permissive).
* `libgssapi_krb5`, `libkrb5`, `libk5crypto`, `libkrb5support`, `libcom_err` (Linux): MIT (Kerberos).
* `libsasl2` (Linux): BSD-3-Clause-style (Cyrus SASL).
* `libpcre` (Linux): BSD-3-Clause.
* `libselinux` (Linux): public domain.
* `libcrypt` (Linux, libxcrypt): LGPL-2.1-or-later. Separate shared file,
  unmodified, replaceable. Text: `licenses/lgpl-2.1.txt`. Source:
  https://github.com/besser82/libxcrypt
* `libkeyutils` (Linux): LGPL-2.1-or-later. Separate shared file, unmodified,
  replaceable. Text: `licenses/lgpl-2.1.txt`. Source:
  https://git.kernel.org/pub/scm/linux/kernel/git/dhowells/keyutils.git
* `psycopg` and `psycopg-binary` themselves: LGPL-3.0-only. Text: `licenses/lgpl-3.0.txt`.

### cryptography

* OpenSSL, linked statically: Apache-2.0.
* Compiled Rust crates, listed with their licences in the `sboms` folder of
  the installed package.

## Other licence texts

* `ujson` (BSD-3-Clause AND TCL): the TCL text is in `licenses/tcl.txt`.
* `sax` (BlueOak-1.0.0, inside the pdfmake bundle): `licenses/blueoak-1.0.0.txt`.
"""


def _lic(comp: dict) -> str:
    out = []
    for entry in comp.get("licenses", []):
        e = entry.get("expression")
        lic = entry.get("license", {})
        out.append(e or lic.get("id") or (lic.get("name") or "unknown").split(" :: ")[-1])
    return "; ".join(out) or "unknown"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _rows(python_bom: dict | None) -> list[tuple[str, str, str, str]]:
    rows = []
    if python_bom is not None:
        for c in python_bom["components"]:
            rows.append(("Python", c["name"], c.get("version", ""), _lic(c)))
    vend = json.loads(VENDORED.read_text(encoding="utf-8"))
    for c in vend["components"]:
        rows.append(("Vendored", c["name"], c.get("version", ""), _lic(c)))
    return sorted(rows, key=lambda r: (r[0], r[1].lower()))


def render(python_bom: dict) -> str:
    out = [HEADER, "## Packages\n",
           "| Kind | Name | Version | Declared licence | Used under |",
           "| --- | --- | --- | --- | --- |"]
    for kind, name, ver, lic in _rows(python_bom):
        used = USED_UNDER.get(_norm(name), "")
        out.append(f"| {kind} | {name} | {ver} | {lic} | {used} |")
    out += ["", "## Reviewed packages", "",
            "Each entry is in `REVIEWED_PACKAGES` in `tools/check_licenses.py`, "
            "by exact version.", ""]
    for (name, ver), why in sorted(check_licenses.REVIEWED_PACKAGES.items()):
        out.append(f"* `{name} {ver}`: {why}")
    return "\n".join(out) + "\n"


def table_entries(text: str) -> set[tuple[str, str, str]]:
    found = set()
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0] in ("Python", "Vendored"):
            found.add((cells[0], _norm(cells[1]), cells[2]))
    return found


def expected() -> set[tuple[str, str, str]]:
    want = set()
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)", line)
        if m:
            want.add(("Python", _norm(m.group(1)), m.group(2)))
    vend = json.loads(VENDORED.read_text(encoding="utf-8"))
    for c in vend["components"]:
        want.add(("Vendored", _norm(c["name"]), c.get("version", "")))
    return want


def check(python_bom: dict | None) -> list[str]:
    if not NOTICES.exists():
        return ["THIRD_PARTY_NOTICES.md is missing"]
    have = table_entries(NOTICES.read_text(encoding="utf-8"))
    want = expected()
    if python_bom is not None:
        want |= {("Python", _norm(c["name"]), c.get("version", ""))
                 for c in python_bom["components"]}
    problems = [f"not in notices: {k} {n} {v}" for k, n, v in sorted(want - have)]
    problems += [f"in notices but not shipped: {k} {n} {v}" for k, n, v in sorted(have - want)]
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("sbom", nargs="?", help="Python SBOM (CycloneDX JSON)")
    args = ap.parse_args(argv)
    bom = json.loads(Path(args.sbom).read_text(encoding="utf-8")) if args.sbom else None
    if args.write:
        if bom is None:
            ap.error("--write needs the Python SBOM")
        NOTICES.write_text(render(bom), encoding="utf-8", newline="\n")
        print(f"wrote {NOTICES.name}")
        return 0
    problems = check(bom)
    for p in problems:
        print(p)
    if problems:
        return 1
    print("THIRD_PARTY_NOTICES.md matches requirements.txt and the SBOMs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
