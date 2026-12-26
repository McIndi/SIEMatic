"""Write or check THIRD_PARTY_NOTICES.md.

    python tools/notices.py --write <linux sbom> <windows sbom>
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
`python tools/notices.py --write <linux sbom> <windows sbom>`.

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
* LGPL-3.0-only: `psycopg-pool` 3.3.4, installed from PyPI as a normal
  package. It is not modified, vendored or copied into SIEMatic code, and
  Django's own pool option imports it, so a user can replace it. Source for
  this release: https://github.com/psycopg/psycopg/tree/pool-3.3.4. The full
  LGPL-3.0 and GPL-3.0 texts ship in the container image at
  `/usr/share/licenses/siematic/` and in the release (`licenses/lgpl-3.0.txt`
  and `licenses/gpl-3.0.txt`).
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
  `numpy.libs`, unmodified. Text: `licenses/lgpl-2.1.txt`. What is proven:
  file `numpy.libs/libquadmath-2284e583-a9307bba.so.0.0.0` in
  `numpy-2.5.2-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl`,
  sha256 `6bc3069003caec1f075be3c51ae8355332f081fa9465910c4b5724e7fe7d8ad4`.
  The wheel metadata names no GCC version and the file has no compiler
  string. The only compiler strings in the wheel are in
  `libscipy_openblas64_` (GCC 14.2.1 and 8.5.0); they do not show which GCC
  built libquadmath. Generic source tree, not a version: https://gcc.gnu.org/git/?p=gcc.git;a=tree;f=libquadmath
  Checked for numpy 2.5.2 by listing each wheel: the Linux wheel above holds
  `numpy.libs/` with `libgfortran-83c28eba-468e71e5.so.5.0.0`,
  `libquadmath-2284e583-a9307bba.so.0.0.0` and `libscipy_openblas64_-61654e39.so`;
  the Windows wheel's `numpy.libs` holds `libscipy_openblas64_` and
  `msvcp140` (no libquadmath); the macOS arm64 wheel
  (`numpy-2.5.2-cp314-cp314-macosx_14_0_arm64.whl`) has no `*.libs` or
  `.dylibs` folder. So the LGPL library is in the Linux wheel only, which is
  the container image platform.
  * OPEN: numpy libgfortran and libquadmath: the exact GCC version they were built from, and the source URL for that version (Grant or counsel).
  * OPEN: numpy libquadmath: how source is delivered (LGPL offer or link) for release builds (Grant or counsel).
  * OPEN: numpy libquadmath: replacement or relinking terms for users of a closed build (Grant or counsel).
* `msvcp140` (Windows): Microsoft Visual C++ Redistributable, Microsoft Software License Terms.
  Shipped only as the unmodified file inside the wheel, never alone.
  * OPEN: msvcp140 (numpy and pandas Windows wheels): notice issue only, the licence is approved. The text of the Microsoft Software License Terms is not yet in this repository (Grant or counsel).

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
  unmodified. Text: `licenses/lgpl-2.1.txt`. Proven: file
  `psycopg_binary.libs/libcrypt-bc2db45e.so.1`, sha256
  `e2a6f6ff300e287a60dfc0c6fdb76ee01e333068df7c60b4e87453d942ccda65`, in
  `psycopg_binary-3.3.5-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl`;
  it carries the compiler string GCC 10.2.1 and no libxcrypt version.
  Project: https://github.com/besser82/libxcrypt
  * OPEN: psycopg-binary libcrypt: the exact libxcrypt version and its source URL (Grant or counsel).
* `libkeyutils` (Linux): LGPL-2.1-or-later. Separate shared file, unmodified.
  Text: `licenses/lgpl-2.1.txt`. Proven: file
  `psycopg_binary.libs/libkeyutils-dfe70bd6.so.1.5`, sha256
  `c29e41b03cf4b2dffbfb4960946e2b42f82c0ca5d53d231d3f0fc597ba274488`; the
  binary contains the string `1.5.8`. Project:
  https://git.kernel.org/pub/scm/linux/kernel/git/dhowells/keyutils.git
  * OPEN: psycopg-binary libkeyutils: that 1.5.8 is the keyutils release, and the source URL for that exact version (Grant or counsel).
* OPEN: psycopg-binary (libcrypt, libkeyutils): how source is delivered, and replacement or relinking terms for users of a closed build (Grant or counsel).
* `psycopg` and `psycopg-binary` themselves: LGPL-3.0-only. Text: `licenses/lgpl-3.0.txt`.

### cryptography

* OpenSSL 4.0.2, linked statically: Apache-2.0. Version read with
  `cryptography.hazmat.backends.openssl.backend.openssl_version_text()` on
  cryptography 50.0.1 (Windows wheel: "OpenSSL 4.0.2 25 Aug 2026"); the Linux
  wheel's `_rust.abi3.so` carries the same string. Licence text copied from
  the `openssl-4.0.2` tag: `licenses/openssl-4.0.2-apache-2.0.txt`.
* Compiled Rust crates, listed with their licences in the `sboms` folder of
  the installed package.

## Open items

Lines marked OPEN (the word, then a colon, at the start of the item) name a component and the fact that is still
missing. They are allowed in the source repository. `tools/check_notices_open.py`
fails a closed-build release while any remain.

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


_REQ = re.compile(r"\s*([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)\s*(?:;\s*([^#]*))?")
_MARKER = re.compile(r"(sys_platform|platform_system|os_name)\s*(==|!=)\s*'([^']*)'$")


def marker_applies(marker: str, platform: str) -> bool:
    """Evaluate the one marker shape this repo uses. Anything else raises, so
    a new kind of marker cannot pass unnoticed."""
    if not marker:
        return True
    m = _MARKER.match(marker.strip())
    if not m or m.group(1) != "sys_platform":
        raise ValueError(f"unsupported requirement marker: {marker!r}")
    same = platform == m.group(3)
    return same if m.group(2) == "==" else not same


def requirement_rows() -> set[tuple[str, str, str]]:
    """(name, version, marker) for every pinned line of requirements.txt."""
    rows = set()
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        m = _REQ.match(line)
        if m and not line.lstrip().startswith("#"):
            rows.add((_norm(m.group(1)), m.group(2), (m.group(3) or "").strip()))
    return rows


def _rows(boms: list[dict]) -> list[tuple[str, str, str, str, str]]:
    """Table rows: kind, name, version, licence, marker. Every requirement
    must be found in one of the SBOMs, which supply the licence."""
    found = {}
    for bom in boms:
        for c in bom["components"]:
            found[(_norm(c["name"]), c.get("version", ""))] = (c["name"], _lic(c))
    rows = []
    for name, ver, marker in sorted(requirement_rows()):
        if (name, ver) not in found:
            raise SystemExit(
                f"{name} {ver} is in requirements.txt but in none of the given SBOMs. "
                "Pass one SBOM per platform (a Windows-only package needs the Windows SBOM).")
        rows.append(("Python", found[(name, ver)][0], ver, found[(name, ver)][1], marker))
    vend = json.loads(VENDORED.read_text(encoding="utf-8"))
    for c in vend["components"]:
        rows.append(("Vendored", c["name"], c.get("version", ""), _lic(c), ""))
    return sorted(rows, key=lambda r: (r[0], r[1].lower()))


def render(boms: list[dict]) -> str:
    out = [HEADER, "## Packages\n",
           "| Kind | Name | Version | Declared licence | Used under | Only when |",
           "| --- | --- | --- | --- | --- | --- |"]
    for kind, name, ver, lic, marker in _rows(boms):
        used = USED_UNDER.get(_norm(name), "")
        only = f"`{marker}`" if marker else ""
        out.append(f"| {kind} | {name} | {ver} | {lic} | {used} | {only} |")
    out += ["", "## Reviewed packages", "",
            "Each entry is in `REVIEWED_PACKAGES` in `tools/check_licenses.py`, "
            "by exact version.", ""]
    for (name, ver), why in sorted(check_licenses.REVIEWED_PACKAGES.items()):
        out.append(f"* `{name} {ver}`: {why}")
    return "\n".join(out) + "\n"


def table_entries(text: str) -> set[tuple[str, str, str, str]]:
    found = set()
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 6 and cells[0] in ("Python", "Vendored"):
            found.add((cells[0], _norm(cells[1]), cells[2], cells[5].strip("`")))
    return found


def check(python_bom: dict | None, platform: str | None = None) -> list[str]:
    """Two comparisons, each failing both ways:
    1. the notices table equals requirements.txt (with markers) plus the
       vendored SBOM;
    2. given a Python SBOM built on `platform`, its packages equal the
       requirements whose marker applies on that platform."""
    if not NOTICES.exists():
        return ["THIRD_PARTY_NOTICES.md is missing"]
    platform = platform or sys.platform
    have = table_entries(NOTICES.read_text(encoding="utf-8"))
    want = {("Python", n, v, m) for n, v, m in requirement_rows()}
    vend = json.loads(VENDORED.read_text(encoding="utf-8"))
    want |= {("Vendored", _norm(c["name"]), c.get("version", ""), "") for c in vend["components"]}
    problems = [f"notices lack: {k} {n} {v} {m}".rstrip() for k, n, v, m in sorted(want - have)]
    problems += [f"notices list something not pinned: {k} {n} {v} {m}".rstrip()
                 for k, n, v, m in sorted(have - want)]
    if python_bom is not None:
        try:
            here = {(n, v) for n, v, m in requirement_rows() if marker_applies(m, platform)}
        except ValueError as exc:
            return problems + [str(exc)]
        actual = {(_norm(c["name"]), c.get("version", "")) for c in python_bom["components"]}
        problems += [f"SBOM lacks a package required on {platform}: {n} {v}"
                     for n, v in sorted(here - actual)]
        problems += [f"SBOM has a package not required on {platform}: {n} {v}"
                     for n, v in sorted(actual - here)]
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--platform", help="sys.platform value the SBOM was built on (default: this one)")
    ap.add_argument("sbom", nargs="*", help="--write: one Python SBOM per platform "
                    "(CycloneDX JSON). --check: the one SBOM built on --platform.")
    args = ap.parse_args(argv)
    if args.write == args.check:
        ap.error("give exactly one of --write or --check")
    if args.check and len(args.sbom) > 1:
        ap.error("--check takes at most one SBOM (the one built on --platform); "
                 "run it once per platform SBOM")
    boms = [json.loads(Path(f).read_text(encoding="utf-8")) for f in args.sbom]
    bom = boms[0] if boms else None
    if args.write:
        if not boms:
            ap.error("--write needs the Python SBOM of every platform that "
                     "requirements.txt names (Linux and Windows)")
        NOTICES.write_text(render(boms), encoding="utf-8", newline="\n")
        print(f"wrote {NOTICES.name}")
        return 0
    problems = check(bom, args.platform)
    for p in problems:
        print(p)
    if problems:
        return 1
    print("THIRD_PARTY_NOTICES.md matches requirements.txt and the SBOMs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
