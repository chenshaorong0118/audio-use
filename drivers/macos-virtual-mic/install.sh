#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")"
bundle=build/AudioUseVirtualAudio.driver
if [[ ! -f "$bundle/Contents/MacOS/AudioUseVirtualAudio" ]] || \
   [[ AudioUseVirtualAudio.c -nt "$bundle/Contents/MacOS/AudioUseVirtualAudio" ]] || \
   [[ ring_buffer.h -nt "$bundle/Contents/MacOS/AudioUseVirtualAudio" ]] || \
   [[ Info.plist -nt "$bundle/Contents/Info.plist" ]]; then
    ./build.sh
fi
codesign --verify --strict "$bundle"
destination=/Library/Audio/Plug-Ins/HAL/AudioUseVirtualAudio.driver
sudo mkdir -p /Library/Audio/Plug-Ins/HAL
sudo rm -rf "$destination"
sudo ditto "$bundle" "$destination"
sudo chown -R root:wheel "$destination"
sudo chmod -R 755 "$destination"
sudo killall coreaudiod
echo "Installed AudioUse Virtual Mic/Sink and AudioUse Voice Mic/Sink (4 devices). Reopen call/voice apps."
