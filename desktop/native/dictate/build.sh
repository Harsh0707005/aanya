#!/bin/sh
# Build the dictation helper. Usage: build.sh <output binary>
# Needs the macOS 26 SDK (Xcode 26). Exits non-zero when it cannot build; the
# app then uses the server for transcription instead.
set -e
OUT="${1:?usage: build.sh <output binary>}"
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$(dirname "$OUT")"
ARCH="$(uname -m)"
xcrun swiftc -O -target "${ARCH}-apple-macos26.0" -o "$OUT" "$DIR/main.swift"
codesign --force --sign - "$OUT" >/dev/null 2>&1 || true
echo "built $OUT"
