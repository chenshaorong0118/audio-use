# AudioUse Virtual Audio for macOS

MIT-licensed, user-space CoreAudio AudioServerPlugIn for routing AI voice into a
call without physical audio hardware. There are two independent devices:

| Device | UID | Streams | Native format |
| --- | --- | --- | --- |
| AudioUse Virtual Mic | `AudioUseVirtualMic_UID` | Input only, mono | 48 kHz float32 |
| AudioUse Virtual Sink | `AudioUseVirtualSink_UID` | Output only, stereo | 48 kHz float32 |

Both report USB transport (`'usb '`) and clock domain 1. Their ModelUIDs are
`AudioUseVirtualMic_ModelUID` and `AudioUseVirtualSink_ModelUID`. Each exposes
master volume (0–1 scalar, −96–0 dB) and mute controls. Controls reset to unity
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
   **AudioUse Virtual Mic** as the microphone. Where an app follows the macOS
   default input, select this mic in System Settings → Sound → Input.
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

## Timing and queue behavior

Both devices use the same monotonic `mach_absolute_time` anchor and timebase
conversion at 48 kHz. `GetZeroTimeStamp` recomputes the latest completed
16384-frame period on every call. The anchor and seed reset when the first
device begins IO after both devices were stopped; starting the other device
does not reset a running timeline. Each device has an independent, protected
IO reference count, so stopping one client leaves other clients running.

The fixed ring has capacity for 65536 mono float32 samples. Each slot stores
its float bits and a sequence tag in one lock-free 64-bit atomic word, allowing
safe overwrite while the consumer runs. HAL supplies one mixed sink writer
and fans the single mic read stream out to input clients. The producer makes
only the newest 4800 frames (100 ms) readable, even with no mic running. If the
reader falls more than 4800 frames behind, it jumps to the newest 960 frames
(20 ms). Underruns and overwritten samples yield silence. Starting the first
mic client discards queued audio from before that session.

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
advancing shared clock. `test_driver.c` exercises the real interface with
a mock host; it does not install or load the driver into CoreAudio.

After installation, manually check both devices in Audio MIDI Setup: the mic
must show one input and no output, and the sink no input and two outputs.
Confirm mic volume/mute in System Settings, route a voice/test tone through
the sink, and verify each target call app lists and receives the mic. Test a
second simultaneous mic client, stop/restart playback, and confirm no old
audio or remote-call echo returns. Live app acceptance and acoustic behavior
require this installed-driver check.

Implementation follows Apple's
[AudioServerPlugInDriverInterface](https://developer.apple.com/documentation/coreaudio/audioserverplugindriverinterface)
and the installed SDK headers. The SDK names the default-device selectors
`kAudioDevicePropertyDeviceCanBeDefaultDevice` and
`kAudioDevicePropertyDeviceCanBeDefaultSystemDevice`.

See [LICENSE](LICENSE). The driver is an original implementation with no
BlackHole or other third-party driver source included.
