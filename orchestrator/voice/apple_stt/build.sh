#!/bin/sh
# Builds the Apple speech CLI to the path given as $1 (default ~/.aanya/bin/apple_stt).
# The Info.plist is embedded so macOS can ask for Speech Recognition permission for the launching terminal.
set -e
cd "$(dirname "$0")"
OUT="${1:-$HOME/.aanya/bin/apple_stt}"
mkdir -p "$(dirname "$OUT")"
swiftc -O -o "$OUT" main.swift -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist
echo "built $OUT"
