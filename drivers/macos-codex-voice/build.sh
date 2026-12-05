#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p bin
# Keep compiler caches in a writable scratch location, outside the repository.
export CLANG_MODULE_CACHE_PATH="${TMPDIR:-/tmp}/audio-use-swift-module-cache"
swiftc -O -framework Cocoa -framework ApplicationServices -framework CoreGraphics \
  codex_voice_helper.swift -o bin/codex-voice-helper
