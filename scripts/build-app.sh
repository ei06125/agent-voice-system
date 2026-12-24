#!/bin/bash
# Build and sign "DraftEARs.app" from this checkout.
#
#   scripts/build-app.sh [--output <dir>] [--bundle-id <id>]    default: build/
#
# The app carries its own copy of plugin/, so what runs with its microphone
# permission is what was signed. Signing uses scripts/sign-app.sh; run its
# `create` once first. Prints the path of the app.

set -euo pipefail

repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
output="$repo/build"
bundle_id=""

while [ $# -gt 0 ]; do
  case "$1" in
    --output) output="${2:?--output needs a directory}"; shift 2 ;;
    --bundle-id) bundle_id="${2:?--bundle-id needs an identifier}"; shift 2 ;;
    *) sed -n '2,/^$/{s/^# \{0,1\}//;p;}' "$0"; exit 1 ;;
  esac
done

version="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$repo/plugin/lib/donna_ears/__init__.py")"
[ -n "$version" ] || { echo "build-app: cannot read the version" >&2; exit 1; }

mkdir -p "$output"
stage="$(mktemp -d "$output/.build.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
app="$stage/DraftEARs.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
swiftc -O -o "$app/Contents/MacOS/AgentVoiceSystem" "$repo/app/main.swift"
cp "$repo/app/Info.plist" "$app/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$version" "$app/Contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$app/Contents/Info.plist"
# For the About box: builds between releases share a version number.
commit="$(git -C "$repo" describe --always --dirty --exclude '*' 2>/dev/null || true)"
plutil -insert DonnaCommit -string "${commit:-unknown}" "$app/Contents/Info.plist"
[ -z "$bundle_id" ] || plutil -replace CFBundleIdentifier -string "$bundle_id" "$app/Contents/Info.plist"
rsync -a --exclude __pycache__ "$repo/plugin" "$app/Contents/Resources/"
SIGN_ENTITLEMENTS="$repo/app/entitlements.plist" "$repo/scripts/sign-app.sh" sign "$app" >&2

target="$output/DraftEARs.app"
rm -rf "$target"
mv "$app" "$target"
echo "$target"
