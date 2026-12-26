#!/usr/bin/env bash
# Build the release SBOM files into sbom/dist/. Run from the repository root:
#
#     bash tools/build_sbom.sh
#     bash tools/build_sbom.sh --generate-only
#
# --generate-only writes the files and skips the licence and notices checks.
# Use it when you change a dependency, before the notices are regenerated
# (the notices are stale then, so the full run would stop). Run the full
# script afterwards. Never use it for a release.
#
# Needs Python 3.13 or newer. Makes two throwaway virtual environments in a
# temp folder: one with only requirements.txt (the shipped packages) and one
# with the pinned SBOM tools. Nothing is installed into your own environment.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
out="$root/sbom/dist"
mkdir -p "$out"

bin() { if [ -d "$1/bin" ]; then echo "$1/bin"; else echo "$1/Scripts"; fi; }
# Windows (Git Bash) needs the .exe suffix for the Python path given to pip.
py() { if [ -e "$(bin "$1")/python.exe" ]; then echo "$(bin "$1")/python.exe"; else echo "$(bin "$1")/python"; fi; }

# Runtime environment, without pip so it holds only shipped packages.
python -m venv --without-pip "$work/runtime"
python -m pip --python "$(py "$work/runtime")" install -q -r "$root/requirements.txt"

# Pinned SBOM tools in their own environment.
python -m venv "$work/tools"
"$(py "$work/tools")" -m pip install -q -r "$root/tools/requirements-sbom.txt"

"$(bin "$work/tools")/cyclonedx-py" environment "$work/runtime" \
  --spec-version 1.6 --output-format JSON --mc-type application \
  --output-reproducible --validate \
  --output-file "$out/siematic-python.cdx.json"
cp "$root/sbom/vendored.cdx.json" "$out/vendored.cdx.json"
cp "$root/LICENSE" "$root/THIRD_PARTY_NOTICES.md" "$out/"
# A release asset must be a file, so the licence texts travel in one archive.
rm -f "$out/siematic-licences.zip"
"$(py "$work/tools")" - "$root/sbom/licenses" "$out/siematic-licences.zip" <<'PY'
import sys, zipfile
from pathlib import Path
src, dest = Path(sys.argv[1]), sys.argv[2]
with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted(src.iterdir()):
        z.write(f, f"licenses/{f.name}")
PY

if [ "${1:-}" = "--generate-only" ]; then
  ls -l "$out"
  echo "generate-only: licence and notices checks skipped"
  exit 0
fi

# Fail if the notices do not match the SBOMs, or a licence is not accepted.
"$(py "$work/runtime")" "$root/tools/check_licenses.py"
python "$root/tools/notices.py" --check "$out/siematic-python.cdx.json"
ls -l "$out"
# Every release asset is a regular file; see tools/upload_release_assets.sh.
