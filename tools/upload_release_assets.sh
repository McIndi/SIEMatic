#!/usr/bin/env bash
# Attach the SBOM files to a GitHub release.
#
#     bash tools/upload_release_assets.sh <tag> [--dry-run]
#
# The files are named one by one. Each must be a regular file in sbom/dist/
# (made by tools/build_sbom.sh), because `gh release upload` takes files, not
# folders. --dry-run prints the exact command and each file with its size and
# SHA-256, and uploads nothing.
#
# There is no --clobber: a second upload of the same name fails on purpose, so
# a published asset is never replaced silently. Delete the asset by hand to
# replace it.
set -euo pipefail

tag="${1:?usage: upload_release_assets.sh <tag> [--dry-run]}"
dry="${2:-}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dist="$root/sbom/dist"

assets=(
  siematic-python.cdx.json
  vendored.cdx.json
  THIRD_PARTY_NOTICES.md
  LICENSE
  siematic-licences.zip
)

paths=()
for name in "${assets[@]}"; do
  if [ ! -f "$dist/$name" ]; then
    echo "missing release asset (not a regular file): $dist/$name" >&2
    exit 1
  fi
  paths+=("$dist/$name")
done

# Nothing else may sit in the folder: a new file must be added to the list.
extra="$(cd "$dist" && ls -A | grep -vxF -f <(printf '%s\n' "${assets[@]}") || true)"
if [ -n "$extra" ]; then
  echo "files in sbom/dist not in the asset list: $extra" >&2
  exit 1
fi

if [ "$dry" = "--dry-run" ]; then
  echo "DRY RUN: gh release upload $tag ${assets[*]}"
  for p in "${paths[@]}"; do
    printf '%s  %s bytes  sha256 %s\n' "$(basename "$p")" "$(wc -c < "$p" | tr -d ' ')" "$(python -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$p")"
  done
  exit 0
fi

gh release view "$tag" >/dev/null 2>&1 \
  || gh release create "$tag" --title "$tag" --generate-notes
gh release upload "$tag" "${paths[@]}"
