# Software bill of materials

SIEMatic ships CycloneDX 1.6 JSON SBOMs with every release, next to `LICENSE`
and `THIRD_PARTY_NOTICES.md`.

| File | Source |
| --- | --- |
| `siematic-python.cdx.json` | Built at release by `cyclonedx-py` from an environment that holds only `requirements.txt`. Not committed. |
| `vendored.cdx.json` | Written by hand. One entry per vendored front-end package, with the file hashes from `tools/vendor_manifest.json`. Committed. |

There is no npm manifest or `package-lock.json`. The files under
`static/vendor` come from npm packages through `tools/vendor_assets.py`, and
`tools/vendor_manifest.json` pins their versions and SHA-256 digests. So
`@cyclonedx/cyclonedx-npm` has nothing to read here. If an npm project is
added, commit its `package-lock.json` and run `@cyclonedx/cyclonedx-npm` at a
pinned version, as the policy asks.

## Build

    bash tools/build_sbom.sh

The script builds, then runs the licence check and the notices check, and
exits non-zero if either fails. The files are already written by then.
For a dependency change use `--generate-only` (see the last section).

The script writes `sbom/dist/` with the two SBOMs, `LICENSE`,
`THIRD_PARTY_NOTICES.md` and `siematic-licences.zip` (the texts in `sbom/licenses`). The tool versions are pinned in
`tools/requirements-sbom.txt`. The `release` workflow runs the same script on
a `v*` tag and attaches those five files to the GitHub release with
`tools/upload_release_assets.sh`, which names each file (`gh release upload`
takes files, not folders). `bash tools/upload_release_assets.sh <tag> --dry-run`
lists exactly what would be uploaded. There is no `--clobber`: an asset that
exists is never replaced silently.

`python tools/check_notices_open.py` fails while the notices hold an OPEN
item. The release workflow has that step ready but disabled until SIEMatic has
a closed build.

## Check

    python tools/check_licenses.py     # in an environment with only requirements.txt
    python tools/notices.py --check    # notices match requirements.txt and vendored SBOM
    python -m unittest discover -s tools -p "test_*.py"

CI runs these in the `licence-check` job. The check fails on a blocked licence,
a missing licence, or an LGPL, MPL-2.0 or native-bundling package that has no
`REVIEWED_PACKAGES` entry for its exact version in `tools/check_licenses.py`.

## When you change a dependency

1. Update `requirements.txt` (or `tools/vendor_manifest.json` and `sbom/vendored.cdx.json`).
2. Run the check. Add a `REVIEWED_PACKAGES` entry, with the reason, if it asks.
3. Build the Python SBOM on each platform that `requirements.txt` names,
   with the generation-only mode, which skips the notices check that is
   stale at this point:
   `bash tools/build_sbom.sh --generate-only` on Linux and on Windows. Copy
   each `sbom/dist/siematic-python.cdx.json` to a different name
   (`linux.cdx.json`, `windows.cdx.json`).
4. Regenerate the notices from both:
   `python tools/notices.py --write linux.cdx.json windows.cdx.json`.
   It stops with an error if a pinned package is in none of the SBOMs, for
   example `pywin32` without the Windows one.
5. Run the full `bash tools/build_sbom.sh` on each platform. It now passes
   the licence and notices checks, as CI does. Do not use `--generate-only`
   for a release.
