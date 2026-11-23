#!/bin/bash
# Cut a release of donna from this checkout and install it.
#
#   scripts/release.sh 1.1.0               bump, test, commit, tag v1.1.0, install
#   scripts/release.sh 1.1.0 --no-install  stop after the tag
#   scripts/release.sh 1.1.0 --skip-tests  do not run the test suite first
#   scripts/release.sh 1.1.0 --push        also push the branch and the tag to origin
#
# A release is a git tag, and scripts/install.sh installs a tag. This script is
# the step before it: the installed copy is cached by version, so new work only
# reaches Claude Code under a new version number. It
#
#   1. refuses to run unless everything is committed, so the tag holds exactly
#      what was tested;
#   2. writes the version to the four places that state it (a test keeps them
#      in step): pyproject.toml, plugin/.claude-plugin/plugin.json,
#      plugin/lib/donna_ears/__init__.py and uv.lock;
#   3. runs the tests and the linter;
#   4. commits the bump as "Release v<version>" and tags it;
#   5. runs scripts/install.sh, which replaces the installed copy.
#
# Nothing leaves the machine unless --push is given. Sessions that are already
# running keep the old listener: start a new one afterwards.

set -euo pipefail

repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version=""
install=1
tests=1
push=0

usage() { sed -n '2,/^$/{s/^# \{0,1\}//;p;}' "$0"; }
die() { echo "release: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --no-install) install=0; shift ;;
    --skip-tests) tests=0; shift ;;
    --push) push=1; shift ;;
    -h | --help) usage; exit 0 ;;
    -*) die "unknown argument: $1 (try --help)" ;;
    *) [ -z "$version" ] || die "one version only"; version="${1#v}"; shift ;;
  esac
done

[ -n "$version" ] || die "which version? e.g. scripts/release.sh 1.1.0 (try --help)"
echo "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || die "'$version' is not of the form 1.2.3"
tag="v$version"

cd "$repo"
command -v uv >/dev/null 2>&1 || die "uv is not on PATH (brew install uv)"
[ -z "$(git status --porcelain)" ] ||
  die "there are uncommitted changes; commit or stash them first, so the tag holds what was tested"
git rev-parse -q --verify "refs/tags/$tag" >/dev/null && die "tag $tag already exists"

current="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' plugin/lib/donna_ears/__init__.py)"
[ -n "$current" ] || die "cannot read the current version"
[ "$current" != "$version" ] || die "this checkout already is $version, and $tag does not exist: git tag $tag"

# Undo the bump if anything below fails, so a failed release leaves no trace.
restore() {
  git checkout -q -- pyproject.toml uv.lock plugin/.claude-plugin/plugin.json \
    plugin/lib/donna_ears/__init__.py 2>/dev/null || true
}
trap restore ERR

echo "release: $current -> $version"
sed -i '' "s/^version = \"$current\"\$/version = \"$version\"/" pyproject.toml
sed -i '' "s/\"version\": \"$current\"/\"version\": \"$version\"/" plugin/.claude-plugin/plugin.json
sed -i '' "s/^__version__ = \"$current\"\$/__version__ = \"$version\"/" plugin/lib/donna_ears/__init__.py
uv lock --quiet

if [ "$tests" -eq 1 ]; then
  uvx ruff check plugin tests
  uvx ruff format --check plugin tests
  uv run --with pytest pytest -q tests
else
  # The one test a release cannot do without: every place agrees on the version.
  uv run --with pytest pytest -q tests/test_plugin_layout.py
fi

git add pyproject.toml uv.lock plugin/.claude-plugin/plugin.json plugin/lib/donna_ears/__init__.py
git commit -q -m "Release $tag"
git tag "$tag"
trap - ERR
echo "release: committed and tagged $tag on $(git rev-parse --abbrev-ref HEAD)"

if [ "$push" -eq 1 ]; then
  git push origin HEAD "$tag"
fi

if [ "$install" -eq 1 ]; then
  "$repo/scripts/install.sh" --ref "$tag"
else
  echo "release: not installed. To install it: scripts/install.sh --ref $tag"
fi
