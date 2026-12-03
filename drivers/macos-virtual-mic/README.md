# AudioUse Virtual Audio for macOS

MIT-licensed, user-space CoreAudio AudioServerPlugIn for routing AI voice into a
call without physical audio hardware. Four devices form two isolated one-way pairs:

| Group | Device | UID | ModelUID | Streams |
| --- | --- | --- | --- | --- |
| 0 | AudioUse Virtual Mic | `AudioUseVirtualMic_UID` | `AudioUseVirtualMic_ModelUID` | Input only, mono |
| 0 | AudioUse Virtual Sink | `AudioUseVirtualSink_UID` | `AudioUseVirtualSink_ModelUID` | Output only, stereo |
| 1 | AudioUse Voice Mic | `AudioUseVoiceMic_UID` | `AudioUseVoiceMic_ModelUID` | Input only, mono |
| 1 | AudioUse Voice Sink | `AudioUseVoiceSink_UID` | `AudioUseVoiceSink_ModelUID` | Output only, stereo |

All use 48 kHz float32, report USB transport (`'usb '`) and clock domain 1.
Group 0 preserves its original names, UIDs, ModelUIDs, object IDs and formats.
Each device exposes master volume (0–1 scalar, −96–0 dB) and mute controls. Controls reset to unity
gain/unmuted when the driver host loads; settings are not persisted.

This topology targets the input-device filtering observed with macOS WeChat
4.x and Phone/FaceTime, and also supports Tencent Meeting and Zoom. It reports
USB metadata entirely in software. App picker acceptance must be checked on
the installed macOS/app versions; the local tests do not open those apps.

## Build

Requires macOS 11 or later and Xcode command line tools with an SDK supporting
Apple Silicon and Intel. From the repository root:

```sh
./drivers/macos-virtual-mic/build.sh
```

The script builds and runs `test_ring.c` and `test_driver.c`, compiles a universal
arm64/x86_64 bundle with `clang -Wall -Wextra -Werror -O2`, validates the plist,
and ad-hoc signs/verifies `build/AudioUseVirtualAudio.driver`. Build artifacts
are ignored by Git. This is a local ad-hoc build, without notarization.

## Install / remove

Run these yourself when ready. Installing or removing restarts CoreAudio and
interrupts audio sessions, so end active calls first.

```sh
./drivers/macos-virtual-mic/install.sh
# To remove later:
./drivers/macos-virtual-mic/uninstall.sh
```

The installer builds when necessary, copies the bundle into
`/Library/Audio/Plug-Ins/HAL/AudioUseVirtualAudio.driver`, sets `root:wheel` and
755 permissions, then runs
`sudo killall coreaudiod`. macOS launchd immediately respawns coreaudiod; this
restart works with System Integrity Protection (SIP) enabled.
The uninstaller removes only that bundle and restarts the same service.
Reopen audio and call apps after installation/removal.

## Route AI voice into a call

1. Set gateway/desktop bridge playback to **AudioUse Virtual Sink**.
2. In WeChat, Phone/FaceTime, Tencent Meeting, or Zoom, choose
   **AudioUse Virtual Mic** as the microphone using its own device selector.
   If an app only follows the system default, record that limitation; this
   workflow does not change system defaults.
3. Keep the call app's speaker output on a separate playback device and capture
   the other party through the gateway's per-process capture path. Send only
   generated AI voice into the sink.
4. Grant microphone/capture access in System Settings when requested. Run
   `.venv/bin/python -m agent.cli doctor` to inspect detection and routing hints.

The signal path is strictly one-way:

```text
AI playback → Virtual Sink (stereo) → average L/R → bounded mono queue
           → Virtual Mic (mono) → call app microphone
```

The driver never monitors the mic into speakers or reads any physical input.
There is no internal feedback route. Keeping remote call audio out of the sink
prevents a digital echo loop; the driver does not perform acoustic echo
cancellation or remove echo already present in audio supplied by an app.

The sink's native stream is interleaved stereo: `(L + R) / 2`. CoreAudio handles
conversion for mono client streams (including `sounddevice` with `channels=1`)
and regular stereo clients such as `afplay`. For direct stereo PCM, duplicate
a mono voice into both channels for unity gain. The mic always emits mono.

## Two desktop apps without an internal echo loop

Use group 0 for the call app and group 1 for native desktop Voice:

```text
WeChat/Phone received audio → per-process capture → Gateway uplink
  → desktop_voice playback → Voice Sink → ring[1] → Voice Mic → Codex/ChatGPT input
Codex/ChatGPT spoken audio → per-process capture (CATapMuted) → Gateway downlink
  → call-side playback → Virtual Sink → ring[0] → Virtual Mic → WeChat/Phone input
```

The queues and all four devices' gains, mutes, buffer sizes and IO counts are
independent. There is no cross-pair audio path, BlackHole dependency or
user-created Aggregate Device. The software driver advertises USB metadata;
it does not create physical hardware or guarantee acoustic echo cancellation.
Keep each app's own speaker output out of both microphone-feed sinks. Use
CATapMuted on supported capture paths to suppress external playback while
retaining captured PCM. The current call-side start API does not expose mute;
use a separate headphone/monitor output there and verify actual routing.
See [desktop bridge configuration](../../docs/DESKTOP-VOICE-BRIDGE.md).

## Timing and queue behavior

All four devices use the same monotonic `mach_absolute_time` anchor and timebase
conversion at 48 kHz. `GetZeroTimeStamp` recomputes the latest completed
16384-frame period on every call. The anchor and seed reset when the first
device begins IO after all four devices were stopped; starting another device
does not reset a running timeline. Each device has an independent, protected
IO reference count, so stopping one client leaves other clients running.

Each of the two fixed rings has capacity for 65536 mono float32 samples. Each slot stores
its float bits and a sequence tag in one lock-free 64-bit atomic word, allowing
safe overwrite while the consumer runs. HAL supplies one mixed sink writer
and fans the single mic read stream out to input clients. The producer makes
only the newest 4800 frames (100 ms) readable, even with no mic running. If the
reader falls more than 4800 frames behind, it jumps to the newest 960 frames
(20 ms). Underruns and overwritten samples yield silence. Starting the first
mic client discards queued audio from before that session in its own pair
only, even while the other pair is running.

These are queue limits, not an end-to-end latency guarantee. Normal IO uses
512-frame buffers, a 64-frame safety offset, and reported device latency 0.
The frame size is settable from 64 to 4096 through host-approved device
configuration changes; the only advertised sample rate is 48000 Hz.

`DoIOOperation` does no allocation, locking, logging, or system calls. Gain/mute
are atomic snapshots per block, applied on sink write and mic read. Input mute
still drains the queue. The driver has no network, filesystem, or IPC audio
path and does not change default devices on its own.

## Verification

`build.sh` tests stereo averaging, gains/mutes, silence on underrun, overflow,
wraparound, stale-audio discard, concurrent ring access, device metadata,
device/stream IO scopes and wildcards, scoped stream lists/configurations,
legacy device stream formats, configuration changes, IO refcounts and the
advancing shared clock across all four devices, simultaneous +0.5/-0.25
signals without cross-talk, pair-local restart discard, and independent
volume/mute controls. `test_driver.c` exercises the real interface with
a mock host; it does not install or load the driver into CoreAudio.

After installation, check all four devices in Audio MIDI Setup: each mic
must show one input/no output, each sink no input/two outputs, all 48 kHz
float32 with the UIDs above. Without changing system defaults:

1. Confirm WeChat/Phone still lists and receives Virtual Mic; select Voice Mic
   in Codex/ChatGPT and ensure speaking into a physical mic is not heard.
2. Feed distinct signals into both sinks simultaneously; each mic must receive
   only its own sink. Restart Voice Mic with unread group-0 audio and check it
   survives; change Voice gain/mute and check group 0 is unchanged.
3. Test a second mic client, restart apps, and test USB hotplug. Confirm device
   selection persists and stale audio does not return.
4. Run two-way calls with per-process capture/CATapMuted as applicable; verify
   captured PCM stays active, no unwanted speaker playback and no echo.

This batch was developed on Windows. macOS `clang`/`build.sh`, installation,
app picker acceptance and two-app bidirectional live calls remain pending.
The C tests above are added coverage, not a claim they ran on this host.

Implementation follows Apple's
[AudioServerPlugInDriverInterface](https://developer.apple.com/documentation/coreaudio/audioserverplugindriverinterface)
and the installed SDK headers. The SDK names the default-device selectors
`kAudioDevicePropertyDeviceCanBeDefaultDevice` and
`kAudioDevicePropertyDeviceCanBeDefaultSystemDevice`.

See [LICENSE](LICENSE). The driver is an original implementation with no third-party driver source included.
