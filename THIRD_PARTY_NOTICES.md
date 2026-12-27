# Third-party notices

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

## Packages

| Kind | Name | Version | Declared licence | Used under | Only when |
| --- | --- | --- | --- | --- | --- |
| Python | annotated-doc | 0.0.5 | MIT |  |  |
| Python | asgiref | 3.12.1 | BSD-3-Clause; BSD License |  |  |
| Python | attrs | 26.1.0 | MIT |  |  |
| Python | autobahn | 26.10.1 | MIT |  |  |
| Python | Automat | 25.4.16 | MIT |  |  |
| Python | cbor2 | 6.1.4 | MIT |  |  |
| Python | certifi | 2026.10.18 | MPL-2.0; Mozilla Public License 2.0 (MPL 2.0) |  |  |
| Python | cffi | 2.1.1 | MIT-0 |  |  |
| Python | channels | 4.3.2 | BSD License |  |  |
| Python | charset-normalizer | 3.5.1 | MIT |  |  |
| Python | cheroot | 11.1.2 | BSD License |  |  |
| Python | CherryPy | 18.10.0 | Freely Distributable; BSD License |  |  |
| Python | colorama | 0.4.6 | BSD License |  |  |
| Python | constantly | 23.10.4 | MIT |  |  |
| Python | crispy-bootstrap5 | 2026.9 | MIT |  |  |
| Python | croniter | 6.2.4 | MIT |  |  |
| Python | cryptography | 50.0.1 | Apache-2.0 OR BSD-3-Clause |  |  |
| Python | daphne | 4.2.3 | BSD License |  |  |
| Python | Django | 6.1.4 | BSD-3-Clause |  |  |
| Python | django-crispy-forms | 2.7 | MIT |  |  |
| Python | django-filter | 26.1 | BSD License |  |  |
| Python | django-pandas | 0.6.7 | BSD License |  |  |
| Python | djangorestframework | 3.18.2 | BSD-3-Clause |  |  |
| Python | drf-spectacular | 0.30.0 | BSD-3-Clause |  |  |
| Python | hyperlink | 21.0.0 | MIT |  |  |
| Python | idna | 3.19 | BSD-3-Clause |  |  |
| Python | Incremental | 24.11.0 | MIT |  |  |
| Python | inflection | 0.5.1 | MIT |  |  |
| Python | jaraco.collections | 5.2.1 | MIT |  |  |
| Python | jaraco.context | 6.1.2 | MIT |  |  |
| Python | jaraco.functools | 4.6.0 | MIT |  |  |
| Python | jaraco.text | 4.3.0 | MIT |  |  |
| Python | jsonschema | 4.26.0 | MIT |  |  |
| Python | jsonschema-specifications | 2025.9.1 | MIT |  |  |
| Python | Markdown | 3.10.3 | BSD-3-Clause |  |  |
| Python | markdown-it-py | 4.2.0 | MIT |  |  |
| Python | mdurl | 0.1.2 | MIT |  |  |
| Python | more-itertools | 11.1.0 | MIT |  |  |
| Python | mozilla-django-oidc | 5.0.2 | MPL-2.0 |  |  |
| Python | msgpack | 1.2.3 | Apache-2.0 |  |  |
| Python | numpy | 2.5.2 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |  |  |
| Python | packaging | 26.3 | Apache-2.0 OR BSD-2-Clause |  |  |
| Python | pandas | 3.0.5 | BSD License |  |  |
| Python | portend | 3.2.1 | MIT |  |  |
| Python | psutil | 7.2.2 | BSD-3-Clause |  |  |
| Python | psycopg | 3.3.5 | LGPL-3.0-only |  |  |
| Python | psycopg-binary | 3.3.5 | LGPL-3.0-only |  |  |
| Python | psycopg-pool | 3.3.4 | LGPL-3.0-only |  |  |
| Python | pycparser | 3.0 | BSD-3-Clause |  |  |
| Python | Pygments | 2.21.0 | BSD-2-Clause |  |  |
| Python | PyJWT | 2.15.0 | MIT |  |  |
| Python | pyOpenSSL | 26.4.0 | Apache Software License |  |  |
| Python | python-dateutil | 2.9.0.post0 | Apache Software License; BSD License | BSD-3-Clause |  |
| Python | pywin32 | 312 | Python-2.0 |  | `sys_platform == 'win32'` |
| Python | PyYAML | 6.0.3 | MIT |  |  |
| Python | referencing | 0.37.0 | MIT |  |  |
| Python | requests | 2.34.2 | Apache-2.0; Apache Software License |  |  |
| Python | rich | 15.0.0 | MIT |  |  |
| Python | rpds-py | 2026.6.3 | MIT |  |  |
| Python | service-identity | 26.1.0 | MIT |  |  |
| Python | setuptools | 84.1.0 | MIT |  |  |
| Python | shellingham | 1.5.4 | ISC |  |  |
| Python | six | 1.17.0 | MIT |  |  |
| Python | sqlparse | 0.6.1 | BSD License |  |  |
| Python | tempora | 5.12.0 | Apache-2.0 |  |  |
| Python | Twisted | 26.10.0 | MIT |  |  |
| Python | txaio | 26.6.1 | MIT |  |  |
| Python | typer | 0.27.2 | MIT |  |  |
| Python | typer-slim | 0.24.0 | MIT |  |  |
| Python | typing_extensions | 4.16.0 | PSF-2.0 |  |  |
| Python | tzdata | 2026.3 | Apache-2.0 |  |  |
| Python | ujson | 6.0.0 | BSD-3-Clause AND TCL |  |  |
| Python | uritemplate | 4.2.0 | unknown |  |  |
| Python | urllib3 | 2.8.0 | MIT |  |  |
| Python | watchdog | 6.0.0 | Apache-2.0; Apache Software License |  |  |
| Python | websockets | 17.1 | BSD-3-Clause |  |  |
| Python | whitenoise | 6.12.0 | MIT |  |  |
| Python | zc.lockfile | 4.0 | ZPL-2.1; Zope Public License |  |  |
| Python | zope.interface | 8.6 | ZPL-2.1 |  |  |
| Vendored | bootstrap | 5.3.8 | MIT |  |  |
| Vendored | chart.js | 4.5.1 | MIT |  |  |
| Vendored | datatables.net | 2.3.8 | MIT |  |  |
| Vendored | datatables.net-bs5 | 2.3.8 | MIT |  |  |
| Vendored | datatables.net-buttons | 3.2.6 | MIT |  |  |
| Vendored | datatables.net-buttons-bs5 | 3.2.6 | MIT |  |  |
| Vendored | jquery | 3.7.1 | MIT |  |  |
| Vendored | jszip | 3.10.1 | MIT OR GPL-3.0-or-later | MIT |  |
| Vendored | pdfmake | 0.2.23 | MIT |  |  |
| Vendored | Roboto | embedded in pdfmake vfs_fonts.js | Apache-2.0 |  |  |
| Vendored | sax | 1.8.1 | BlueOak-1.0.0 |  |  |

## Reviewed packages

Each entry is in `REVIEWED_PACKAGES` in `tools/check_licenses.py`, by exact version.

* `certifi 2026.10.18`: MPL-2.0. Used unmodified as an installed package. No MPL file is changed.
* `cherrypy 18.10.0`: Classifiers say 'Freely Distributable' and 'BSD License'. The LICENSE.md in the wheel is the BSD-3-Clause text. Used under BSD-3-Clause.
* `jszip 3.10.1`: Vendored file. Dual licence, MIT or GPL-3.0-or-later. Used under MIT. The file header names both and pako (MIT).
* `mozilla-django-oidc 5.0.2`: MPL-2.0. Used unmodified as an installed package. No MPL file is changed.
* `numpy 2.5.2`: Bundles LGPL libquadmath (LGPL-2.1-or-later) as a separate shared library in numpy.libs, unmodified, replaceable. The Linux wheel's libgfortran is GPL-3.0-or-later with the GCC Runtime Library Exception, allowed for closed builds. See THIRD_PARTY_NOTICES.md.
* `pandas 3.0.5`: The License field holds the BSD-3-Clause text followed by the licence texts of code pandas includes (PSF, and others that mention the GPL only as a comparison). The classifier says BSD License and the LICENSE file in the wheel is BSD-3-Clause.
* `psycopg 3.3.5`: LGPL-3.0-only. Stays a separate, replaceable pip package that is never copied into or modified with our code. Source: https://github.com/psycopg/psycopg.
* `psycopg-binary 3.3.5`: LGPL-3.0-only. Bundles LGPL libraries in the Linux wheel as separate, unmodified, replaceable shared files in psycopg_binary.libs: libcrypt (libxcrypt, LGPL-2.1-or-later) and libkeyutils (LGPL-2.1-or-later). Plain psycopg with a system libpq works instead. Every bundled library is listed in THIRD_PARTY_NOTICES.md.
* `psycopg-pool 3.3.4`: LGPL-3.0-only. Unmodified, dynamically imported by Django's pool option, replaceable. Installed from PyPI as a normal package, not vendored. Source: https://github.com/psycopg/psycopg/tree/pool-3.3.4.
* `python-dateutil 2.9.0.post0`: Metadata says only 'Dual License'. The LICENSE file in the wheel offers BSD-3-Clause or Apache-2.0, both on the allow list. Used under BSD-3-Clause.
