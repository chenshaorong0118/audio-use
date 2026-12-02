#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")"
if [[ "$(uname -s)" != Darwin ]]; then
    echo "This CoreAudio driver requires macOS and the Xcode command line tools." >&2
    exit 1
fi
mkdir -p build
flags=(-std=c11 -Wall -Wextra -Werror -O2)
xcrun clang "${flags[@]}" -pthread test_ring.c -o build/test_ring
./build/test_ring
xcrun clang "${flags[@]}" -framework CoreFoundation -framework CoreAudio \
    test_driver.c -o build/test_driver
./build/test_driver
bundle=build/AudioUseVirtualAudio.driver
rm -rf "$bundle"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources"
cp Info.plist "$bundle/Contents/Info.plist"
cp LICENSE "$bundle/Contents/Resources/LICENSE"
plutil -lint "$bundle/Contents/Info.plist"
# Universal bundle: coreaudiod may load either architecture on Intel/Apple Silicon.
xcrun clang "${flags[@]}" -arch arm64 -arch x86_64 -mmacosx-version-min=11.0 \
    -fvisibility=hidden -bundle -framework CoreFoundation -framework CoreAudio \
    AudioUseVirtualAudio.c -o "$bundle/Contents/MacOS/AudioUseVirtualAudio"
codesign --force --sign - "$bundle"
codesign --verify --strict "$bundle"
echo "Built $PWD/$bundle"
