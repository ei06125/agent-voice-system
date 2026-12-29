#!/bin/bash
# Install, upgrade or remove donna as a pinned release.
#
#   scripts/install.sh                       install the version of this checkout
#   scripts/install.sh --ref v1.0.1          install (or move to) another tag
#   scripts/install.sh --source <git url>    take the release from a remote
#   scripts/install.sh --app-only            only the app, built from this checkout as it is
#   scripts/install.sh --uninstall           remove the plugin, its marketplace and the app
#
#   --applications <dir>   where the app goes (default /Applications)
#   --no-open              do not open the app afterwards
#
# The app, "DraftEARs", runs the listeners so that they use its own
# microphone permission and not the terminal's. It is built here from the same
# tag as the plugin and signed with a certificate made on this Mac
# (scripts/sign-app.sh), which is what lets an upgrade keep the permission.
#
# Why this is not just `claude plugin marketplace add <this directory>`: a
# marketplace added from a directory is loaded in place, so every later edit of
# the checkout would change what all sessions run. Here the plugin is cloned at
# a git tag into Claude Code's plugin cache, which is a snapshot: the checkout
# can be edited, or deleted, without touching the installed copy. The small
# marketplace that points at the tag lives in $DONNA_HOME/marketplace.
#
# Environment: DONNA_HOME (default ~/.donna) holds the marketplace, settings,
# transcripts and models. CLAUDE_CONFIG_DIR moves Claude Code's own state, which
# is how this script is rehearsed without touching the real one.

set -euo pipefail

MARKETPLACE=donna-release
PLUGIN=donna
SCOPE=user

repo="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
home="${DONNA_HOME:-$HOME/.donna}"
dir="$home/marketplace"
source_url=""
ref=""
uninstall=0
app_only=0
open_app=1
applications=/Applications
app_name="DraftEARs.app"
old_app_name="Agent Voice System.app"  # its name before the rename
bundle_id=com.ei06125.agent-voice-system
work=""

usage() { sed -n '2,/^$/{s/^# \{0,1\}//;p;}' "$0"; }
die() { echo "install: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ref) ref="${2:?--ref needs a tag}"; shift 2 ;;
    --source) source_url="${2:?--source needs a git url}"; shift 2 ;;
    --scope) SCOPE="${2:?--scope needs user, project or local}"; shift 2 ;;
    --uninstall) uninstall=1; shift ;;
    --app-only) app_only=1; shift ;;
    --applications) applications="${2:?--applications needs a directory}"; shift 2 ;;
    --no-open) open_app=0; shift ;;
    -h | --help) usage; exit 0 ;;
    *) die "unknown argument: $1 (try --help)" ;;
  esac
done

trap '[ -z "$work" ] || rm -rf "$work"' EXIT

# ----------------------------------------------------------------------------
# Fail unless the installed app, if any, is this one and not a namesake.
check_installed_app() {
  local target="$applications/$app_name"
  [ -e "$target" ] || return 0
  [ "$(plutil -extract CFBundleIdentifier raw "$target/Contents/Info.plist" 2>/dev/null)" = "$bundle_id" ] ||
    die "$target is a different app; not touching it"
}

# ----------------------------------------------------------------------------
# Succeed when this app is still installed under its old name.
has_old_app() {
  [ "$(plutil -extract CFBundleIdentifier raw "$applications/$old_app_name/Contents/Info.plist" 2>/dev/null)" = "$bundle_id" ]
}

# ----------------------------------------------------------------------------
# Quit the app serving this DONNA_HOME. It stops its listeners first.
quit_app() {
  local pid
  pid="$(cat "$home/ears/run/app.lock" 2>/dev/null || true)"
  [ -n "$pid" ] || return 0
  case "$(ps -o comm= -p "$pid" 2>/dev/null)" in */AgentVoiceSystem) ;; *) return 0 ;; esac
  kill -TERM "$pid" 2>/dev/null || return 0
  for _ in $(seq 100); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.1
  done
  die "the running app (pid $pid) did not quit"
}

# ----------------------------------------------------------------------------
has_compiler() { xcode-select -p >/dev/null 2>&1 && command -v swiftc >/dev/null 2>&1; }

# ----------------------------------------------------------------------------
# $DONNA_HOME holds transcripts: whatever is created in it is for this user only.
private_dir() { (umask 077 && mkdir -p "$1"); }

# ----------------------------------------------------------------------------
# Build and sign the app into $work.
# $1: the checkout to build from.
build_app() {
  # Before the signing identity is made in the keychain.
  has_compiler || die "no Swift compiler, which the app needs: xcode-select --install"
  "$1/scripts/sign-app.sh" create
  "$1/scripts/build-app.sh" --output "$work/app" >/dev/null
}

# ----------------------------------------------------------------------------
# Put the built app in place and record where it is, which is what makes
# `ears listen` use it. The new app goes in before the old one quits, because
# a session that loses the app opens it again at once.
place_app() {
  local target="$applications/$app_name" incoming="$applications/.incoming-$$.app"
  ditto "$work/app/$app_name" "$incoming"
  [ ! -e "$target" ] || mv "$target" "$work/previous.app"
  mv "$incoming" "$target"
  if has_old_app; then mv "$applications/$old_app_name" "$work/renamed.app"; fi
  (umask 077 && printf '%s\n' "$target" >"$home/app-path")
  quit_app
  echo "Installed $target"
  if [ "$open_app" -eq 1 ]; then
    open -n -g --env "DONNA_HOME=$home" "$target"
    echo "The first time, macOS asks whether it may use the microphone: allow it."
  fi
}

if [ "$app_only" -eq 1 ] && [ "$uninstall" -eq 0 ]; then
  check_installed_app
  private_dir "$home"
  work="$(mktemp -d)"
  build_app "$repo"
  place_app
  exit 0
fi

command -v claude >/dev/null 2>&1 || die "claude is not on PATH"

installed() { claude plugin list 2>/dev/null | grep -q "${PLUGIN}@${MARKETPLACE}"; }
declared() { claude plugin marketplace list 2>/dev/null | grep -q "❯ ${MARKETPLACE}\$"; }

if [ "$uninstall" -eq 1 ]; then
  check_installed_app
  rm -f "$home/app-path"
  quit_app
  rm -rf "${applications:?}/$app_name"
  if has_old_app; then rm -rf "${applications:?}/$old_app_name"; fi
  installed && claude plugin uninstall "${PLUGIN}@${MARKETPLACE}" --scope "$SCOPE"
  declared && claude plugin marketplace remove "$MARKETPLACE"
  [ -f "$dir/.claude-plugin/marketplace.json" ] && rm "$dir/.claude-plugin/marketplace.json"
  echo "Removed. Transcripts, settings and models are still in $home (delete it to remove them too)."
  echo "The signing certificate stays in your keychain, so a reinstall keeps the microphone permission."
  exit 0
fi

# What the release needs from the machine. The speech model and the voice are
# downloaded on first use, so they are not checked here.
missing=""
command -v uv >/dev/null 2>&1 || missing="$missing uv"
command -v whisper-server >/dev/null 2>&1 || missing="$missing whisper-cpp"
[ -z "$missing" ] || die "missing:$missing   (brew install$missing)"
# The on-screen "mic on" pill is compiled on first use. Without a compiler the
# listener still runs and says the pill is missing, so this only warns. A release
# that has the app cannot be built without one: build_app stops then.
if ! has_compiler; then
  echo "install: warning: no Swift compiler, so the on-screen microphone indicator cannot be built." >&2
  echo "install:          xcode-select --install   (or set \"indicator\": \"off\" in $home/config.json)" >&2
fi

[ -n "$source_url" ] || source_url="file://$repo"
if [ -z "$ref" ]; then
  version="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$repo/plugin/lib/donna_ears/__init__.py")"
  [ -n "$version" ] || die "cannot read the version from this checkout; pass --ref"
  ref="v$version"
fi

# Fail now, in words, rather than inside `claude plugin install`.
if [ "${source_url#file://}" != "$source_url" ]; then
  git -C "${source_url#file://}" rev-parse -q --verify "refs/tags/$ref" >/dev/null ||
    die "no tag $ref in ${source_url#file://} (git tag $ref <commit>)"
else
  git ls-remote --exit-code --tags "$source_url" "$ref" >/dev/null ||
    die "no tag $ref at $source_url"
fi

# Build before changing anything, so that a failed build leaves the old version.
check_installed_app
work="$(mktemp -d)"
git clone --quiet --depth 1 --branch "$ref" "$source_url" "$work/source" 2>/dev/null ||
  die "cannot clone $ref from $source_url"
has_app=0
if [ -x "$work/source/scripts/build-app.sh" ]; then
  has_app=1
  build_app "$work/source"
fi

private_dir "$dir/.claude-plugin"
cat >"$dir/.claude-plugin/marketplace.json" <<EOF
{
  "name": "$MARKETPLACE",
  "owner": { "name": "Pedro Oliveira" },
  "metadata": { "description": "donna, pinned to a release tag" },
  "plugins": [
    {
      "name": "$PLUGIN",
      "source": { "source": "git-subdir", "url": "$source_url", "path": "plugin", "ref": "$ref" },
      "description": "Live microphone transcripts pushed into the Claude Code session while it runs, and replies spoken back."
    }
  ]
}
EOF

# Reinstalling is the upgrade path: the cache is keyed by version, and
# `claude plugin update` only follows a marketplace that has moved.
installed && claude plugin uninstall "${PLUGIN}@${MARKETPLACE}" --scope "$SCOPE" >/dev/null
declared && claude plugin marketplace remove "$MARKETPLACE" >/dev/null
claude plugin marketplace add "$dir" --scope "$SCOPE"
claude plugin install "${PLUGIN}@${MARKETPLACE}" --scope "$SCOPE"
if [ "$has_app" -eq 1 ]; then
  place_app
else
  echo "install: $ref has no app: its listener uses the terminal's microphone permission."
fi

echo
claude plugin list 2>/dev/null | grep -A4 "${PLUGIN}@${MARKETPLACE}" || true
echo
echo "Installed $PLUGIN $ref (scope: $SCOPE). Start a new Claude Code session: monitors are armed at session start."
echo "Every interactive session on this machine will then open the microphone; \`ears pause\` closes it."
echo "While it is open a pill reading \"DraftEARs · mic on\" floats on screen (built on first use)."
echo "Check the installation: ears doctor   (on PATH inside a session, or run the installed bin/ears)"
