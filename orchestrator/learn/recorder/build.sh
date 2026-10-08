#!/bin/sh
# Builds the learn-mode recorder to $1 (default ~/.aanya/bin/aanya_learn_rec).
# Info.plist is embedded so macOS can attribute microphone / automation prompts.
set -e
cd "$(dirname "$0")"
OUT="${1:-$HOME/.aanya/bin/aanya_learn_rec}"
mkdir -p "$(dirname "$OUT")"
swiftc -O -o "$OUT" main.swift -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist
echo "built $OUT"
