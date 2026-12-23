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
names and versions can differ per platform; the lists cover the Linux wheel
(the container image) and the Windows wheel.

### numpy

* `libscipy_openblas64_` (OpenBLAS and LAPACK): BSD-3-Clause and BSD-3-Clause-Open-MPI.
* `libgfortran` (Linux): GPL-3.0-or-later WITH GCC-exception-3.1.
* `libquadmath` (Linux): LGPL-2.1-or-later.
* `msvcp140` (Windows): Microsoft Visual C++ runtime, redistributable.

Full texts are in the numpy `LICENSE.txt` inside the installed package.
`libgfortran` and `libquadmath` are not on the allow list; see the
reviewed-packages entry for `numpy`.

### pandas

* `msvcp140` (Windows): Microsoft Visual C++ runtime, redistributable.

### psycopg-binary

* `libpq`: PostgreSQL licence.
* `libssl`, `libcrypto` (OpenSSL 3): Apache-2.0.
* `libldap`, `liblber` (Linux): OpenLDAP Public License.
* `libgssapi_krb5`, `libkrb5`, `libk5crypto`, `libkrb5support`, `libcom_err` (Linux): MIT.
* `libsasl2` (Linux): BSD-3-Clause-style (Cyrus SASL).
* `libpcre` (Linux): BSD-3-Clause.
* `libselinux` (Linux): public domain.
* `libcrypt` (Linux, libxcrypt) and `libkeyutils` (Linux): LGPL-2.1-or-later.
  Separate shared files in `psycopg_binary.libs`, so a user can replace them.

### cryptography

* OpenSSL, linked statically: Apache-2.0.
* Compiled Rust crates, listed with their licences in the `sboms` folder of
  the installed package.

## Packages

| Kind | Name | Version | Declared licence | Used under |
| --- | --- | --- | --- | --- |
| Python | annotated-doc | 0.0.5 | MIT |  |
| Python | asgiref | 3.12.1 | BSD-3-Clause; BSD License |  |
| Python | attrs | 26.1.0 | MIT |  |
| Python | autobahn | 26.10.1 | MIT |  |
| Python | Automat | 25.4.16 | MIT |  |
| Python | cbor2 | 6.1.4 | MIT |  |
| Python | certifi | 2026.10.18 | MPL-2.0; Mozilla Public License 2.0 (MPL 2.0) |  |
| Python | cffi | 2.1.1 | MIT-0 |  |
| Python | channels | 4.3.2 | BSD License |  |
| Python | charset-normalizer | 3.5.1 | MIT |  |
| Python | cheroot | 11.1.2 | BSD License |  |
| Python | CherryPy | 18.10.0 | Freely Distributable; BSD License |  |
| Python | colorama | 0.4.6 | BSD License |  |
| Python | constantly | 23.10.4 | MIT |  |
| Python | crispy-bootstrap5 | 2026.9 | MIT |  |
| Python | croniter | 6.2.4 | MIT |  |
| Python | cryptography | 50.0.1 | Apache-2.0 OR BSD-3-Clause |  |
| Python | daphne | 4.2.3 | BSD License |  |
| Python | Django | 6.1.4 | BSD-3-Clause |  |
| Python | django-crispy-forms | 2.7 | MIT |  |
| Python | django-filter | 26.1 | BSD License |  |
| Python | django-pandas | 0.6.7 | BSD License |  |
| Python | djangorestframework | 3.18.2 | BSD-3-Clause |  |
| Python | drf-spectacular | 0.30.0 | BSD-3-Clause |  |
| Python | hyperlink | 21.0.0 | MIT |  |
| Python | idna | 3.19 | BSD-3-Clause |  |
| Python | Incremental | 24.11.0 | MIT |  |
| Python | inflection | 0.5.1 | MIT |  |
| Python | jaraco.collections | 5.2.1 | MIT |  |
| Python | jaraco.context | 6.1.2 | MIT |  |
| Python | jaraco.functools | 4.6.0 | MIT |  |
| Python | jaraco.text | 4.3.0 | MIT |  |
| Python | jsonschema | 4.26.0 | MIT |  |
| Python | jsonschema-specifications | 2025.9.1 | MIT |  |
| Python | Markdown | 3.10.3 | BSD-3-Clause |  |
| Python | markdown-it-py | 4.2.0 | MIT |  |
| Python | mdurl | 0.1.2 | MIT |  |
| Python | more-itertools | 11.1.0 | MIT |  |
| Python | mozilla-django-oidc | 5.0.2 | MPL-2.0 |  |
| Python | msgpack | 1.2.3 | Apache-2.0 |  |
| Python | numpy | 2.5.2 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |  |
| Python | packaging | 26.3 | Apache-2.0 OR BSD-2-Clause |  |
| Python | pandas | 3.0.5 | BSD License |  |
| Python | portend | 3.2.1 | MIT |  |
| Python | psutil | 7.2.2 | BSD-3-Clause |  |
| Python | psycopg | 3.3.5 | LGPL-3.0-only |  |
| Python | psycopg-binary | 3.3.5 | LGPL-3.0-only |  |
| Python | pycparser | 3.0 | BSD-3-Clause |  |
| Python | Pygments | 2.21.0 | BSD-2-Clause |  |
| Python | PyJWT | 2.15.0 | MIT |  |
| Python | pyOpenSSL | 26.4.0 | Apache Software License |  |
| Python | python-dateutil | 2.9.0.post0 | Apache Software License; BSD License | BSD-3-Clause |
| Python | pywin32 | 312 | Python-2.0 |  |
| Python | PyYAML | 6.0.3 | MIT |  |
| Python | referencing | 0.37.0 | MIT |  |
| Python | requests | 2.34.2 | Apache-2.0; Apache Software License |  |
| Python | rich | 15.0.0 | MIT |  |
| Python | rpds-py | 2026.6.3 | MIT |  |
| Python | service-identity | 26.1.0 | MIT |  |
| Python | setuptools | 84.1.0 | MIT |  |
| Python | shellingham | 1.5.4 | ISC |  |
| Python | six | 1.17.0 | MIT |  |
| Python | sqlparse | 0.6.1 | BSD License |  |
| Python | tempora | 5.12.0 | Apache-2.0 |  |
| Python | Twisted | 26.10.0 | MIT |  |
| Python | txaio | 26.6.1 | MIT |  |
| Python | typer | 0.27.2 | MIT |  |
| Python | typer-slim | 0.24.0 | MIT |  |
| Python | typing_extensions | 4.16.0 | PSF-2.0 |  |
| Python | tzdata | 2026.3 | Apache-2.0 |  |
| Python | ujson | 6.0.0 | BSD-3-Clause AND TCL |  |
| Python | uritemplate | 4.2.0 | unknown |  |
| Python | urllib3 | 2.8.0 | MIT |  |
| Python | watchdog | 6.0.0 | Apache-2.0; Apache Software License |  |
| Python | websockets | 17.1 | BSD-3-Clause |  |
| Python | whitenoise | 6.12.0 | MIT |  |
| Python | zc.lockfile | 4.0 | ZPL-2.1; Zope Public License |  |
| Python | zope.interface | 8.6 | ZPL-2.1 |  |
| Vendored | bootstrap | 5.3.8 | MIT |  |
| Vendored | chart.js | 4.5.1 | MIT |  |
| Vendored | datatables.net | 2.3.8 | MIT |  |
| Vendored | datatables.net-bs5 | 2.3.8 | MIT |  |
| Vendored | datatables.net-buttons | 3.2.6 | MIT |  |
| Vendored | datatables.net-buttons-bs5 | 3.2.6 | MIT |  |
| Vendored | jquery | 3.7.1 | MIT |  |
| Vendored | jszip | 3.10.1 | MIT OR GPL-3.0-or-later | MIT |
| Vendored | pdfmake | 0.2.23 | MIT |  |
| Vendored | Roboto | embedded in pdfmake vfs_fonts.js | Apache-2.0 |  |

## Reviewed packages

Each entry is in `REVIEWED_PACKAGES` in `tools/check_licenses.py`, by exact version.

* `certifi 2026.10.18`: MPL-2.0. Used unmodified as an installed package. No MPL file is changed.
* `cherrypy 18.10.0`: Classifiers say 'Freely Distributable' and 'BSD License'. The LICENSE.md in the wheel is the BSD-3-Clause text. Used under BSD-3-Clause.
* `jszip 3.10.1`: Vendored file. Dual licence, MIT or GPL-3.0-or-later. Used under MIT. The file header names both and pako (MIT).
* `mozilla-django-oidc 5.0.2`: MPL-2.0. Used unmodified as an installed package. No MPL file is changed.
* `numpy 2.5.2`: Bundled shared libraries outside the allow list in Linux wheels: libgfortran (GPL-3.0-or-later WITH GCC-exception-3.1, which allows use in non-GPL programs) and libquadmath (LGPL-2.1-or-later). They sit in numpy.libs as separate files, so they stay replaceable. Listed in THIRD_PARTY_NOTICES.md.
* `pandas 3.0.5`: The License field holds the BSD-3-Clause text followed by the licence texts of code pandas includes (PSF, and others that mention the GPL only as a comparison). The classifier says BSD License and the LICENSE file in the wheel is BSD-3-Clause.
* `psycopg 3.3.5`: LGPL-3.0-only. Stays a separate, replaceable pip package that is never copied into or modified with our code. Source: https://github.com/psycopg/psycopg.
* `psycopg-binary 3.3.5`: LGPL-3.0-only. Separate, replaceable package: plain psycopg with a system libpq works instead. The Linux wheel also bundles LGPL libraries (libcrypt, libkeyutils) as separate files in psycopg_binary.libs. Listed in THIRD_PARTY_NOTICES.md.
* `python-dateutil 2.9.0.post0`: Metadata says only 'Dual License'. The LICENSE file in the wheel offers BSD-3-Clause or Apache-2.0, both on the allow list. Used under BSD-3-Clause.
* `ujson 6.0.0`: BSD-3-Clause AND TCL. The TCL part is the University of California and Sun permissive notice for a numeric decoder. TCL is not on the policy allow list, so this entry is provisional until Grant rules.
