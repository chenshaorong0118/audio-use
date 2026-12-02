#!/bin/bash
# SPDX-License-Identifier: MIT
set -euo pipefail
sudo rm -rf /Library/Audio/Plug-Ins/HAL/AudioUseVirtualAudio.driver
sudo killall coreaudiod
echo "Removed AudioUse Virtual Audio. Reopen audio apps."
