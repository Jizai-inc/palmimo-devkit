#!/usr/bin/env bash
# Prints the release type for an SDK tag matching vX.Y.Z or vX.Y.Z-rcN.
# See doc/guides/releasing.md for how the workflow uses the result.
set -euo pipefail

tag="${1:?usage: classify_release_tag.sh TAG}"

if [[ ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$ ]]; then
  echo "tag $tag is not vX.Y.Z, optionally with -rcN" >&2
  exit 1
fi

if [[ "$tag" =~ -rc[0-9]+$ ]]; then
  echo "prerelease"
else
  echo "release"
fi
