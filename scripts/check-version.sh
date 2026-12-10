#!/usr/bin/env bash
# Outputs version, tag and released (true when this version needs a release).
set -euo pipefail

GITHUB_OUTPUT="${GITHUB_OUTPUT:-/dev/null}"

[ -f model2primes.py ] || { echo "::error::model2primes.py not found" >&2; exit 1; }
[ "$(grep -c '^__version__ = ' model2primes.py)" -eq 1 ] || { echo "::error::Expected exactly one __version__ in model2primes.py" >&2; exit 1; }
version=$(grep '^__version__ = ' model2primes.py | cut -d'"' -f2 | tr -d '[:space:]')
tag="v$version"

echo "version=$version" >> "$GITHUB_OUTPUT"
echo "tag=$tag" >> "$GITHUB_OUTPUT"

if git ls-remote --tags origin "$tag" | grep -q "refs/tags/$tag$"; then
    echo "$tag already exists, nothing to release"
    echo "released=false" >> "$GITHUB_OUTPUT"
    exit 0
fi

# Canonical semver only.
canonical=$(npx --yes semver@7 -- "$version" 2>/dev/null) || true
if [ -z "$canonical" ] || [ "$canonical" != "$version" ]; then
    echo "::error::Invalid version: $version (expected canonical semver like 1.2.3)" >&2
    exit 1
fi

# Newer than every existing v* tag. 0.0.0-0 is a sentinel: empty output means npx failed.
git fetch --tags --force --quiet
tags=$(git tag -l 'v*' | sed -n 's/^v\([0-9]\)/\1/p')
if [ -n "$tags" ]; then
    # shellcheck disable=SC2086
    latest=$(npx --yes semver@7 -- 0.0.0-0 $tags 2>/dev/null | tail -1) || true
    if [ -z "$latest" ]; then
        echo "::error::npx --yes semver@7 produced no output" >&2
        exit 1
    fi
    if [ "$latest" != "0.0.0-0" ] && ! npx --yes semver@7 -p "$version" -r ">$latest" >/dev/null 2>&1; then
        echo "::error::Version $version is not greater than $latest" >&2
        exit 1
    fi
fi

echo "released=true" >> "$GITHUB_OUTPUT"
