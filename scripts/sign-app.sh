#!/bin/bash
# Sign the app with one lasting self-signed certificate.
#
#   scripts/sign-app.sh create        make the signing identity (once per Mac)
#   scripts/sign-app.sh sign <app>    sign an app bundle with it
#
# macOS ties a permission to the app's designated requirement. An ad-hoc
# signature changes with every build; one certificate gives every build the
# same requirement. This is for apps built on this Mac: it is not
# notarization, and other Macs will not trust it.
#
# Environment: SIGN_IDENTITY names the certificate (`-`: ad hoc, for tests); SIGN_KEYCHAIN is the
# keychain that holds it (default: the user's default keychain);
# SIGN_ENTITLEMENTS is an optional entitlements file.

set -euo pipefail

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Configuration
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

identity="${SIGN_IDENTITY:-Agent Voice System Local Signing}"
keychain="${SIGN_KEYCHAIN:-$(security default-keychain -d user | sed 's/^ *"//; s/"$//')}"
work=""

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Implementation
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

# ----------------------------------------------------------------------------
# Print a message to stderr and exit with status 1.
# $1: the message.
die() {
  echo "sign-app: $*" >&2
  exit 1
}

# ----------------------------------------------------------------------------
# Print the SHA-1 of the signing identity, or nothing when there is none.
# Fails when several identities share the name.
find_identity() {
  local found
  found="$(security find-identity -p codesigning "$keychain" |
    awk -v name="\"$identity\"" 'index($0, name) { print $2 }' | sort -u)"
  [ "$(printf '%s' "$found" | grep -c .)" -le 1 ] || die "several identities are named '$identity'"
  printf '%s' "$found"
}

# ----------------------------------------------------------------------------
# Create the certificate and import its key, usable by codesign.
# Does nothing when the identity exists: a new one would lose the permissions.
create_identity() {
  local existing passphrase
  existing="$(find_identity)"
  if [ -n "$existing" ]; then
    echo "Already there: $identity"
    return
  fi
  umask 077
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cat >"$work/cert.conf" <<EOF
[req]
distinguished_name = name
x509_extensions = extensions
prompt = no
[name]
CN = $identity
[extensions]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
EOF
  /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
    -config "$work/cert.conf" -keyout "$work/key.pem" -out "$work/cert.pem" 2>/dev/null ||
    die "openssl could not create the certificate"
  passphrase="$(/usr/bin/openssl rand -hex 24)"
  printf '%s' "$passphrase" >"$work/pass"
  /usr/bin/openssl pkcs12 -export -name "$identity" -inkey "$work/key.pem" \
    -in "$work/cert.pem" -out "$work/identity.p12" -passout "file:$work/pass"
  security import "$work/identity.p12" -k "$keychain" -P "$passphrase" -T /usr/bin/codesign >/dev/null
  [ -n "$(find_identity)" ] || die "the identity was imported but cannot be found"
  echo "Created: $identity"
}

# ----------------------------------------------------------------------------
# Sign an app bundle and verify the result.
# $1: path to the .app bundle. Prints its designated requirement.
sign_app() {
  local app="$1" hash
  [ -d "$app/Contents" ] || die "not an app bundle: $app"
  if [ "$identity" = - ]; then hash=-; else hash="$(find_identity)"; fi
  [ -n "$hash" ] || die "no signing identity; run: scripts/sign-app.sh create"
  codesign --force --options runtime --timestamp=none \
    ${SIGN_ENTITLEMENTS:+--entitlements "$SIGN_ENTITLEMENTS"} \
    --keychain "$keychain" --sign "$hash" "$app"
  codesign --verify --strict "$app"
  codesign --display --requirements - "$app" 2>/dev/null
}

case "${1:-}" in
  create) create_identity ;;
  sign) sign_app "${2:?sign needs an app bundle}" ;;
  *) sed -n '2,/^$/{s/^# \{0,1\}//;p;}' "$0"; exit 1 ;;
esac
