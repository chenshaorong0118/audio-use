/* SPDX-License-Identifier: MIT
 * Copyright (c) 2026 audio-use contributors
 * A fixed, one-way, user-space HAL driver. No client HAL API calls.
 */
#include <CoreAudio/AudioServerPlugIn.h>
#include <CoreAudio/AudioHardware.h>
#include <CoreFoundation/CoreFoundation.h>
#include <mach/mach_time.h>
#include <stdatomic.h>
#include <pthread.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <limits.h>
#include "ring_buffer.h"

_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "32-bit atomics must be lock-free");
enum {
    Mic = 2, MicStream, MicVolume, MicMute, Sink, SinkStream, SinkVolume, SinkMute,
    VoiceMic, VoiceMicStream, VoiceMicVolume, VoiceMicMute,
    VoiceSink, VoiceSinkStream, VoiceSinkVolume, VoiceSinkMute
};
enum { TimestampPeriod = 16384, MinFrames = 64, MaxFrames = 4096 };
static const Float64 SampleRate = 48000.0;
static AudioServerPlugInHostRef gHost;
static pthread_mutex_t gState = PTHREAD_MUTEX_INITIALIZER;
static UInt32 gReferences;
static _Atomic UInt32 gRunning[4];
static _Atomic UInt32 gBufferFrames[4] = {512, 512, 512, 512};
/* Store float bits in explicitly lock-free integer atomics. */
static _Atomic UInt32 gVolume[4] = {0x3f800000, 0x3f800000, 0x3f800000, 0x3f800000};
static _Atomic UInt32 gMute[4];
static _Atomic unsigned long long gAnchor;
static _Atomic unsigned long long gSeed = 1;
static double gTicksPerFrame;
static AURing gRing[2];
static AudioServerPlugInDriverInterface gInterface;
static AudioServerPlugInDriverInterface *gInterfacePointer = &gInterface;
#define DRIVER (&gInterfacePointer)

/* Called only with validated device/child IDs (the plug-in is index 0). */
static int device_index(AudioObjectID object) { return object < Mic ? 0 : (int)((object - Mic) / 4); }
static int pair_index(AudioObjectID object) { return device_index(object) / 2; }
static AudioObjectID device_for(AudioObjectID object) { return Mic + 4 * device_index(object); }
static Boolean is_mic(AudioObjectID object) { return object == Mic || object == VoiceMic; }
static Boolean is_sink(AudioObjectID object) { return object == Sink || object == VoiceSink; }
static Boolean is_device(AudioObjectID object) { return is_mic(object) || is_sink(object); }
static Boolean is_stream(AudioObjectID object) {
    return object == MicStream || object == SinkStream || object == VoiceMicStream || object == VoiceSinkStream;
}
static Boolean is_volume(AudioObjectID object) {
    return object == MicVolume || object == SinkVolume || object == VoiceMicVolume || object == VoiceSinkVolume;
}
static Boolean is_mute(AudioObjectID object) {
    return object == MicMute || object == SinkMute || object == VoiceMicMute || object == VoiceSinkMute;
}
static Boolean valid_object(AudioObjectID object) { return object >= 1 && object <= VoiceSinkMute; }
static AudioObjectPropertyScope scope_for(AudioObjectID object) {
    return is_mic(device_for(object)) ? kAudioObjectPropertyScopeInput : kAudioObjectPropertyScopeOutput;
}
/* Global/wildcard IO queries describe this one-way device's active side. */
static Boolean includes_io_scope(AudioObjectID object, AudioObjectPropertyScope scope) {
    return scope == kAudioObjectPropertyScopeGlobal || scope == kAudioObjectPropertyScopeWildcard ||
        scope == scope_for(object);
}
static UInt32 channels_for(AudioObjectID object) { return is_mic(device_for(object)) ? 1 : 2; }
static Float32 load_volume(int index) {
    UInt32 bits = atomic_load_explicit(&gVolume[index], memory_order_relaxed);
    Float32 value;
    memcpy(&value, &bits, sizeof(value));
    return value;
}
static Float32 clamp_scalar(Float32 value) { return fminf(1.0f, fmaxf(0.0f, value)); }
static Float32 scalar_to_db(Float32 value) {
    return value <= 0.0f ? -96.0f : fmaxf(-96.0f, 20.0f * log10f(value));
}
static Float32 db_to_scalar(Float32 value) {
    return value <= -96.0f ? 0.0f : powf(10.0f, fminf(value, 0.0f) / 20.0f);
}
static AudioStreamBasicDescription format_for(AudioObjectID object) {
    UInt32 channels = channels_for(object);
    AudioStreamBasicDescription format = {
        .mSampleRate = 48000.0, .mFormatID = kAudioFormatLinearPCM,
        .mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagsNativeEndian | kAudioFormatFlagIsPacked,
        .mBytesPerPacket = channels * sizeof(Float32), .mFramesPerPacket = 1,
        .mBytesPerFrame = channels * sizeof(Float32), .mChannelsPerFrame = channels, .mBitsPerChannel = 32
    };
    return format;
}
static AudioClassID class_for(AudioObjectID object) {
    if (object == kAudioObjectPlugInObject) return kAudioPlugInClassID;
    if (is_device(object)) return kAudioDeviceClassID;
    if (is_stream(object)) return kAudioStreamClassID;
    return is_volume(object) ? kAudioVolumeControlClassID : kAudioMuteControlClassID;
}
static AudioClassID base_class_for(AudioObjectID object) {
    if (is_volume(object)) return kAudioLevelControlClassID;
    if (is_mute(object)) return kAudioBooleanControlClassID;
    return kAudioObjectClassID;
}
static CFStringRef name_for(AudioObjectID object) {
    switch (object) {
        case Mic: return CFSTR("AudioUse Virtual Mic");
        case Sink: return CFSTR("AudioUse Virtual Sink");
        case VoiceMic: return CFSTR("AudioUse Voice Mic");
        case VoiceSink: return CFSTR("AudioUse Voice Sink");
        case MicStream: return CFSTR("AudioUse Mic Input");
        case SinkStream: return CFSTR("AudioUse Sink Output");
        case VoiceMicStream: return CFSTR("AudioUse Voice Mic Input");
        case VoiceSinkStream: return CFSTR("AudioUse Voice Sink Output");
        case MicVolume: case VoiceMicVolume: return CFSTR("Input Volume");
        case MicMute: case VoiceMicMute: return CFSTR("Input Mute");
        case SinkVolume: case VoiceSinkVolume: return CFSTR("Output Volume");
        case SinkMute: case VoiceSinkMute: return CFSTR("Output Mute");
        default: return CFSTR("AudioUse Virtual Audio");
    }
}
static CFStringRef uid_for(AudioObjectID object) {
    switch (device_for(object)) {
        case Mic: return CFSTR("AudioUseVirtualMic_UID");
        case Sink: return CFSTR("AudioUseVirtualSink_UID");
        case VoiceMic: return CFSTR("AudioUseVoiceMic_UID");
        case VoiceSink: return CFSTR("AudioUseVoiceSink_UID");
        default: return NULL;
    }
}
static CFStringRef model_uid_for(AudioObjectID object) {
    switch (device_for(object)) {
        case Mic: return CFSTR("AudioUseVirtualMic_ModelUID");
        case Sink: return CFSTR("AudioUseVirtualSink_ModelUID");
        case VoiceMic: return CFSTR("AudioUseVoiceMic_ModelUID");
        case VoiceSink: return CFSTR("AudioUseVoiceSink_ModelUID");
        default: return NULL;
    }
}
static void notify(AudioObjectID object, UInt32 count, const AudioObjectPropertyAddress *addresses) {
    if (gHost) gHost->PropertiesChanged(gHost, object, count, addresses);
}

static ULONG add_ref(void *driver) {
    if (driver != DRIVER) return 0;
    pthread_mutex_lock(&gState);
    if (gReferences != UINT32_MAX) ++gReferences;
    UInt32 references = gReferences;
    pthread_mutex_unlock(&gState);
    return references;
}
static ULONG release(void *driver) {
    if (driver != DRIVER) return 0;
    pthread_mutex_lock(&gState);
    if (gReferences) --gReferences;
    UInt32 references = gReferences;
    pthread_mutex_unlock(&gState);
    return references; /* Static singleton; never free the interface. */
}
static HRESULT query_interface(void *driver, REFIID uuid, LPVOID *result) {
    if (!result) return E_POINTER;
    *result = NULL;
    if (driver != DRIVER) return E_NOINTERFACE;
    CFUUIDRef requested = CFUUIDCreateFromUUIDBytes(NULL, uuid);
    Boolean matches = requested && (CFEqual(requested, IUnknownUUID) ||
        CFEqual(requested, kAudioServerPlugInDriverInterfaceUUID));
    if (requested) CFRelease(requested);
    if (!matches) return E_NOINTERFACE;
    add_ref(driver);
    *result = DRIVER;
    return S_OK;
}
__attribute__((visibility("default")))
void *AudioUse_Create(CFAllocatorRef allocator, CFUUIDRef requestedType) {
    (void)allocator;
    if (!requestedType || !CFEqual(requestedType, kAudioServerPlugInTypeUUID)) return NULL;
    add_ref(DRIVER);
    return DRIVER;
}
static OSStatus initialize(AudioServerPlugInDriverRef driver, AudioServerPlugInHostRef host) {
    if (driver != DRIVER || !host) return kAudioHardwareIllegalOperationError;
    mach_timebase_info_data_t timebase;
    if (mach_timebase_info(&timebase) != KERN_SUCCESS || !timebase.numer || !timebase.denom)
        return kAudioHardwareUnspecifiedError;
    gTicksPerFrame = (1.0e9 * timebase.denom) / (timebase.numer * SampleRate);
    for (size_t i = 0; i < 2; ++i) au_ring_init(&gRing[i]);
    atomic_store(&gAnchor, mach_absolute_time());
    gHost = host;
    return kAudioHardwareNoError;
}
static OSStatus create_device(AudioServerPlugInDriverRef driver, CFDictionaryRef description,
                              const AudioServerPlugInClientInfo *client, AudioObjectID *device) {
    (void)driver; (void)description; (void)client;
    if (device) *device = kAudioObjectUnknown;
    return kAudioHardwareUnsupportedOperationError;
}
static OSStatus destroy_device(AudioServerPlugInDriverRef driver, AudioObjectID device) {
    (void)driver; (void)device;
    return kAudioHardwareUnsupportedOperationError;
}
static OSStatus device_client(AudioServerPlugInDriverRef driver, AudioObjectID device,
                              const AudioServerPlugInClientInfo *client) {
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    return client ? kAudioHardwareNoError : kAudioHardwareIllegalOperationError;
}
/* Configuration actions are simply validated frame sizes. The host stops IO
 * before performing the change, and discovers/notifies the resulting state. */
static OSStatus perform_change(AudioServerPlugInDriverRef driver, AudioObjectID device,
                               UInt64 action, void *info) {
    (void)info;
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    if (action < MinFrames || action > MaxFrames) return kAudioHardwareIllegalOperationError;
    atomic_store(&gBufferFrames[device_index(device)], (UInt32)action);
    return kAudioHardwareNoError;
}
static OSStatus abort_change(AudioServerPlugInDriverRef driver, AudioObjectID device,
                             UInt64 action, void *info) {
    (void)action; (void)info;
    return driver == DRIVER && is_device(device) ? kAudioHardwareNoError : kAudioHardwareBadObjectError;
}

/* Owned object queries can be scoped and qualified by one or more class IDs. */
static UInt32 object_list(AudioObjectID object, const AudioObjectPropertyAddress *address,
                          UInt32 qualifierSize, const void *qualifier, AudioObjectID *list) {
    AudioObjectID candidates[4];
    UInt32 count = 0, result = 0;
    if (object == kAudioObjectPlugInObject) {
        if (address->mSelector != kAudioPlugInPropertyBoxList &&
            address->mSelector != kAudioPlugInPropertyClockDeviceList) {
            candidates[count++] = Mic; candidates[count++] = Sink;
            candidates[count++] = VoiceMic; candidates[count++] = VoiceSink;
        }
    } else if (is_device(object) && includes_io_scope(object, address->mScope)) {
        if (address->mSelector != kAudioObjectPropertyControlList) candidates[count++] = object + 1;
        if (address->mSelector != kAudioDevicePropertyStreams) {
            candidates[count++] = object + 2; candidates[count++] = object + 3;
        }
    }
    for (UInt32 i = 0; i < count; ++i) {
        Boolean include = true;
        if (address->mSelector == kAudioObjectPropertyOwnedObjects && qualifierSize && qualifier) {
            include = false;
            const AudioClassID *classes = qualifier;
            for (UInt32 j = 0; j < qualifierSize / sizeof(AudioClassID); ++j)
                if (classes[j] == class_for(candidates[i]) || classes[j] == base_class_for(candidates[i]) ||
                    classes[j] == kAudioObjectClassID ||
                    (classes[j] == kAudioControlClassID && (is_volume(candidates[i]) || is_mute(candidates[i]))))
                    include = true;
        }
        if (include) list[result++] = candidates[i];
    }
    return result;
}

/* Single source of truth for property existence, scopes, elements and sizes. */
static OSStatus property_size(AudioObjectID object, const AudioObjectPropertyAddress *a,
                              UInt32 qualifierSize, const void *qualifier, UInt32 *size) {
    if (!valid_object(object)) return kAudioHardwareBadObjectError;
    if (!a || !size) return kAudioHardwareIllegalOperationError;
    if (a->mElement != kAudioObjectPropertyElementMain && a->mElement != kAudioObjectPropertyElementWildcard)
        return kAudioHardwareUnknownPropertyError;
    Boolean global = a->mScope == kAudioObjectPropertyScopeGlobal || a->mScope == kAudioObjectPropertyScopeWildcard;
    Boolean ioScope = a->mScope == kAudioObjectPropertyScopeInput || a->mScope == kAudioObjectPropertyScopeOutput;
    if (!global && !(is_device(object) && ioScope) &&
        !(is_stream(object) && a->mScope == scope_for(object))) return kAudioHardwareUnknownPropertyError;
    *size = sizeof(UInt32);
    if (global) switch (a->mSelector) {
        case kAudioObjectPropertyBaseClass: case kAudioObjectPropertyClass: case kAudioObjectPropertyOwner:
            return kAudioHardwareNoError;
        case kAudioObjectPropertyName: case kAudioObjectPropertyManufacturer:
            *size = sizeof(CFStringRef); return kAudioHardwareNoError;
        default: break;
    }
    if (a->mSelector == kAudioObjectPropertyOwnedObjects ||
        (object == kAudioObjectPlugInObject && (a->mSelector == kAudioPlugInPropertyDeviceList ||
         a->mSelector == kAudioPlugInPropertyBoxList || a->mSelector == kAudioPlugInPropertyClockDeviceList)) ||
        (is_device(object) && (a->mSelector == kAudioDevicePropertyStreams || a->mSelector == kAudioObjectPropertyControlList))) {
        AudioObjectID list[4];
        *size = object_list(object, a, qualifierSize, qualifier, list) * sizeof(AudioObjectID);
        return kAudioHardwareNoError;
    }
    if (object == kAudioObjectPlugInObject) switch (a->mSelector) {
        case kAudioPlugInPropertyBundleID: *size = sizeof(CFStringRef); return kAudioHardwareNoError;
        case kAudioPlugInPropertyTranslateUIDToDevice: return kAudioHardwareNoError;
        default: break;
    }
    if (is_device(object)) {
        /* AUHAL clients also address device-wide properties via Input/Output. */
        switch (a->mSelector) {
            case kAudioDevicePropertyDeviceUID: case kAudioDevicePropertyModelUID:
                *size = sizeof(CFStringRef); return kAudioHardwareNoError;
            case kAudioDevicePropertyTransportType: case kAudioDevicePropertyDeviceIsAlive:
            case kAudioDevicePropertyDeviceIsRunning: case kAudioDevicePropertyIsHidden:
            case kAudioDevicePropertyClockDomain: case kAudioDevicePropertyClockIsStable:
            case kAudioDevicePropertyZeroTimeStampPeriod: case kAudioDevicePropertyBufferFrameSize:
                return kAudioHardwareNoError;
            case kAudioDevicePropertyNominalSampleRate: *size = sizeof(Float64); return kAudioHardwareNoError;
            case kAudioDevicePropertyAvailableNominalSampleRates: case kAudioDevicePropertyBufferFrameSizeRange:
                *size = sizeof(AudioValueRange); return kAudioHardwareNoError;
            default: break;
        }
        switch (a->mSelector) {
            case kAudioDevicePropertyDeviceCanBeDefaultDevice: case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
            case kAudioDevicePropertyLatency: case kAudioDevicePropertySafetyOffset:
                return kAudioHardwareNoError;
            case kAudioDevicePropertyStreamConfiguration:
                *size = offsetof(AudioBufferList, mBuffers) +
                    (includes_io_scope(object, a->mScope) ? sizeof(AudioBuffer) : 0);
                return kAudioHardwareNoError;
            case kAudioDevicePropertyStreamFormat:
                if (!includes_io_scope(object, a->mScope)) break;
                *size = sizeof(AudioStreamBasicDescription); return kAudioHardwareNoError;
            case kAudioDevicePropertyPreferredChannelsForStereo:
                if (a->mScope != scope_for(object)) break;
                *size = 2 * sizeof(UInt32); return kAudioHardwareNoError;
            case kAudioDevicePropertyPreferredChannelLayout:
                if (a->mScope != scope_for(object)) break;
                *size = offsetof(AudioChannelLayout, mChannelDescriptions); return kAudioHardwareNoError;
            default: break;
        }
    }
    if (is_stream(object)) switch (a->mSelector) {
        case kAudioStreamPropertyIsActive: case kAudioStreamPropertyDirection:
        case kAudioStreamPropertyTerminalType: case kAudioStreamPropertyStartingChannel:
        case kAudioStreamPropertyLatency: return kAudioHardwareNoError;
        case kAudioStreamPropertyVirtualFormat: case kAudioStreamPropertyPhysicalFormat:
            *size = sizeof(AudioStreamBasicDescription); return kAudioHardwareNoError;
        case kAudioStreamPropertyAvailableVirtualFormats: case kAudioStreamPropertyAvailablePhysicalFormats:
            *size = sizeof(AudioStreamRangedDescription); return kAudioHardwareNoError;
        default: break;
    }
    if (is_volume(object) || is_mute(object)) switch (a->mSelector) {
        case kAudioControlPropertyScope: case kAudioControlPropertyElement: return kAudioHardwareNoError;
        default: break;
    }
    if (is_volume(object)) switch (a->mSelector) {
        case kAudioLevelControlPropertyScalarValue: case kAudioLevelControlPropertyDecibelValue:
        case kAudioLevelControlPropertyConvertScalarToDecibels: case kAudioLevelControlPropertyConvertDecibelsToScalar:
            *size = sizeof(Float32); return kAudioHardwareNoError;
        case kAudioLevelControlPropertyDecibelRange: *size = sizeof(AudioValueRange); return kAudioHardwareNoError;
        default: break;
    }
    if (is_mute(object) && a->mSelector == kAudioBooleanControlPropertyValue) return kAudioHardwareNoError;
    return kAudioHardwareUnknownPropertyError;
}
static Boolean has_property(AudioServerPlugInDriverRef driver, AudioObjectID object, pid_t pid,
                            const AudioObjectPropertyAddress *address) {
    (void)pid;
    UInt32 size;
    return driver == DRIVER && property_size(object, address, 0, NULL, &size) == kAudioHardwareNoError;
}
static Boolean settable(AudioObjectID object, AudioObjectPropertySelector selector) {
    return (is_device(object) && (selector == kAudioDevicePropertyBufferFrameSize ||
        selector == kAudioDevicePropertyNominalSampleRate || selector == kAudioDevicePropertyStreamFormat)) ||
        (is_volume(object) && (selector == kAudioLevelControlPropertyScalarValue || selector == kAudioLevelControlPropertyDecibelValue)) ||
        (is_mute(object) && selector == kAudioBooleanControlPropertyValue) ||
        (is_stream(object) && (selector == kAudioStreamPropertyVirtualFormat || selector == kAudioStreamPropertyPhysicalFormat));
}
static OSStatus is_settable(AudioServerPlugInDriverRef driver, AudioObjectID object, pid_t pid,
                            const AudioObjectPropertyAddress *address, Boolean *result) {
    (void)pid;
    UInt32 size;
    if (driver != DRIVER) return kAudioHardwareBadObjectError;
    if (!result) return kAudioHardwareIllegalOperationError;
    OSStatus status = property_size(object, address, 0, NULL, &size);
    if (!status) *result = settable(object, address->mSelector);
    return status;
}
static OSStatus get_size(AudioServerPlugInDriverRef driver, AudioObjectID object, pid_t pid,
                        const AudioObjectPropertyAddress *address, UInt32 qualifierSize,
                        const void *qualifier, UInt32 *size) {
    (void)pid;
    if (driver != DRIVER) return kAudioHardwareBadObjectError;
    return property_size(object, address, qualifierSize, qualifier, size);
}
static OSStatus get_data(AudioServerPlugInDriverRef driver, AudioObjectID object, pid_t pid,
                        const AudioObjectPropertyAddress *a, UInt32 qualifierSize, const void *qualifier,
                        UInt32 capacity, UInt32 *used, void *data) {
    (void)pid;
    if (driver != DRIVER) return kAudioHardwareBadObjectError;
    if (!used || (!data && capacity)) return kAudioHardwareIllegalOperationError;
    *used = 0;
    UInt32 size;
    OSStatus status = property_size(object, a, qualifierSize, qualifier, &size);
    if (status) return status;
    AudioObjectID list[4];
    if (a->mSelector == kAudioObjectPropertyOwnedObjects || a->mSelector == kAudioPlugInPropertyDeviceList ||
        a->mSelector == kAudioPlugInPropertyBoxList || a->mSelector == kAudioPlugInPropertyClockDeviceList ||
        a->mSelector == kAudioDevicePropertyStreams || a->mSelector == kAudioObjectPropertyControlList) {
        UInt32 count = object_list(object, a, qualifierSize, qualifier, list);
        *used = (capacity / sizeof(AudioObjectID) < count ? capacity / sizeof(AudioObjectID) : count) * sizeof(AudioObjectID);
        if (*used) memcpy(data, list, *used);
        return kAudioHardwareNoError;
    }
    if (capacity < size) return kAudioHardwareBadPropertySizeError;
    if (size && !data) return kAudioHardwareIllegalOperationError;
    UInt32 value = 0;
    CFStringRef string = NULL;
    int index = device_index(device_for(object));
    switch (a->mSelector) {
        case kAudioObjectPropertyBaseClass: value = base_class_for(object); break;
        case kAudioObjectPropertyClass: value = class_for(object); break;
        case kAudioObjectPropertyOwner: value = object == 1 ? kAudioObjectUnknown : is_device(object) ? 1 : device_for(object); break;
        case kAudioObjectPropertyName: string = name_for(object); break;
        case kAudioObjectPropertyManufacturer: string = CFSTR("AudioUse"); break;
        case kAudioPlugInPropertyBundleID: string = CFSTR("ai.audiouse.VirtualAudio"); break;
        case kAudioPlugInPropertyTranslateUIDToDevice: {
            if (qualifierSize != sizeof(CFStringRef) || !qualifier) return kAudioHardwareBadPropertySizeError;
            CFStringRef uid = *(const CFStringRef *)qualifier;
            if (!uid || CFGetTypeID(uid) != CFStringGetTypeID()) return kAudioHardwareIllegalOperationError;
            value = kAudioObjectUnknown;
            for (AudioObjectID device = Mic; device <= VoiceSink; device += 4)
                if (CFEqual(uid, uid_for(device))) { value = device; break; }
            break;
        }
        case kAudioDevicePropertyDeviceUID: string = uid_for(object); break;
        case kAudioDevicePropertyModelUID: string = model_uid_for(object); break;
        case kAudioDevicePropertyTransportType: value = kAudioDeviceTransportTypeUSB; break;
        case kAudioDevicePropertyDeviceIsAlive: case kAudioDevicePropertyClockIsStable:
        case kAudioDevicePropertyClockDomain: value = 1; break;
        case kAudioDevicePropertyDeviceIsRunning: value = atomic_load(&gRunning[index]) != 0; break;
        case kAudioDevicePropertyIsHidden: case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
        case kAudioDevicePropertyLatency: value = 0; break;
        case kAudioDevicePropertyDeviceCanBeDefaultDevice: value = a->mScope == scope_for(object); break;
        case kAudioDevicePropertySafetyOffset: value = includes_io_scope(object, a->mScope) ? 64 : 0; break;
        case kAudioDevicePropertyZeroTimeStampPeriod: value = TimestampPeriod; break;
        case kAudioDevicePropertyBufferFrameSize: value = atomic_load(&gBufferFrames[index]); break;
        case kAudioDevicePropertyNominalSampleRate: memcpy(data, &SampleRate, size); goto done;
        case kAudioDevicePropertyAvailableNominalSampleRates: case kAudioDevicePropertyBufferFrameSizeRange:
        case kAudioLevelControlPropertyDecibelRange: {
            AudioValueRange range = {48000.0, 48000.0};
            if (a->mSelector == kAudioDevicePropertyBufferFrameSizeRange) range = (AudioValueRange){MinFrames, MaxFrames};
            if (a->mSelector == kAudioLevelControlPropertyDecibelRange) range = (AudioValueRange){-96.0, 0.0};
            memcpy(data, &range, size); goto done;
        }
        case kAudioDevicePropertyStreamConfiguration: {
            /* A zero-buffer list occupies only its header, not sizeof(ABL). */
            memset(data, 0, size);
            AudioBufferList *buffers = data;
            if (includes_io_scope(object, a->mScope)) {
                buffers->mNumberBuffers = 1;
                buffers->mBuffers[0].mNumberChannels = channels_for(object);
            }
            goto done;
        }
        case kAudioDevicePropertyPreferredChannelsForStereo: {
            UInt32 channels[2] = {1, channels_for(object)};
            memcpy(data, channels, size); goto done;
        }
        case kAudioDevicePropertyPreferredChannelLayout: {
            memset(data, 0, size);
            ((AudioChannelLayout *)data)->mChannelLayoutTag = is_mic(object) ? kAudioChannelLayoutTag_Mono : kAudioChannelLayoutTag_Stereo;
            goto done;
        }
        case kAudioStreamPropertyIsActive: case kAudioStreamPropertyStartingChannel: value = 1; break;
        case kAudioStreamPropertyDirection: value = is_mic(device_for(object)); break;
        case kAudioStreamPropertyTerminalType: value = is_mic(device_for(object)) ? kAudioStreamTerminalTypeMicrophone : kAudioStreamTerminalTypeSpeaker; break;
        /* Device StreamFormat aliases stream VirtualFormat ('sfmt'). */
        case kAudioStreamPropertyVirtualFormat: case kAudioStreamPropertyPhysicalFormat: {
            AudioStreamBasicDescription format = format_for(object);
            memcpy(data, &format, size); goto done;
        }
        case kAudioStreamPropertyAvailableVirtualFormats: case kAudioStreamPropertyAvailablePhysicalFormats: {
            AudioStreamRangedDescription format = {format_for(object), {48000.0, 48000.0}};
            memcpy(data, &format, size); goto done;
        }
        case kAudioControlPropertyScope: value = scope_for(object); break;
        case kAudioControlPropertyElement: value = kAudioObjectPropertyElementMain; break;
        case kAudioBooleanControlPropertyValue: value = atomic_load(&gMute[index]); break;
        case kAudioLevelControlPropertyScalarValue: case kAudioLevelControlPropertyDecibelValue:
        case kAudioLevelControlPropertyConvertScalarToDecibels: case kAudioLevelControlPropertyConvertDecibelsToScalar: {
            Float32 scalar = load_volume(index), result;
            if (a->mSelector == kAudioLevelControlPropertyScalarValue) result = scalar;
            else if (a->mSelector == kAudioLevelControlPropertyDecibelValue) result = scalar_to_db(scalar);
            else {
                memcpy(&result, data, sizeof(result)); /* Conversion properties use in/out data. */
                if (!isfinite(result)) return kAudioHardwareIllegalOperationError;
                result = a->mSelector == kAudioLevelControlPropertyConvertScalarToDecibels
                    ? scalar_to_db(clamp_scalar(result)) : db_to_scalar(result);
            }
            memcpy(data, &result, size); goto done;
        }
        default: return kAudioHardwareUnknownPropertyError;
    }
    if (string) {
        CFRetain(string); /* Ownership transfers to the HAL caller, including CFSTRs. */
        memcpy(data, &string, sizeof(string));
    } else memcpy(data, &value, sizeof(value));
done:
    *used = size;
    return kAudioHardwareNoError;
}
static OSStatus set_data(AudioServerPlugInDriverRef driver, AudioObjectID object, pid_t pid,
                        const AudioObjectPropertyAddress *a, UInt32 qualifierSize, const void *qualifier,
                        UInt32 size, const void *data) {
    (void)pid; (void)qualifierSize; (void)qualifier;
    if (driver != DRIVER) return kAudioHardwareBadObjectError;
    UInt32 expected;
    OSStatus status = property_size(object, a, 0, NULL, &expected);
    if (status) return status;
    if (!settable(object, a->mSelector)) return kAudioHardwareUnsupportedOperationError;
    if (size != expected) return kAudioHardwareBadPropertySizeError;
    if (!data) return kAudioHardwareIllegalOperationError;
    int index = device_index(device_for(object));
    if (is_device(object) && a->mSelector == kAudioDevicePropertyNominalSampleRate) {
        Float64 rate;
        memcpy(&rate, data, sizeof(rate));
        return rate == SampleRate ? kAudioHardwareNoError : kAudioHardwareIllegalOperationError;
    }
    if (is_device(object) && a->mSelector == kAudioDevicePropertyBufferFrameSize) {
        UInt32 frames;
        memcpy(&frames, data, sizeof(frames));
        if (frames < MinFrames || frames > MaxFrames) return kAudioHardwareIllegalOperationError;
        if (frames == atomic_load(&gBufferFrames[index])) return kAudioHardwareNoError;
        return gHost ? gHost->RequestDeviceConfigurationChange(gHost, object, frames, NULL) : kAudioHardwareIllegalOperationError;
    }
    if (is_stream(object) || (is_device(object) && a->mSelector == kAudioDevicePropertyStreamFormat)) {
        AudioStreamBasicDescription format = format_for(object), requested;
        memcpy(&requested, data, sizeof(requested));
        if (requested.mSampleRate != format.mSampleRate || requested.mFormatID != format.mFormatID ||
            requested.mFormatFlags != format.mFormatFlags || requested.mBytesPerPacket != format.mBytesPerPacket ||
            requested.mFramesPerPacket != format.mFramesPerPacket || requested.mBytesPerFrame != format.mBytesPerFrame ||
            requested.mChannelsPerFrame != format.mChannelsPerFrame || requested.mBitsPerChannel != format.mBitsPerChannel)
            return kAudioDeviceUnsupportedFormatError;
        return kAudioHardwareNoError;
    }
    if (is_mute(object)) {
        UInt32 mute;
        memcpy(&mute, data, sizeof(mute));
        if (mute > 1) return kAudioHardwareIllegalOperationError;
        if (atomic_exchange(&gMute[index], mute) != mute) notify(object, 1, a);
    } else {
        Float32 volume;
        memcpy(&volume, data, sizeof(volume));
        if (!isfinite(volume)) return kAudioHardwareIllegalOperationError;
        volume = a->mSelector == kAudioLevelControlPropertyScalarValue ? clamp_scalar(volume) : db_to_scalar(volume);
        UInt32 bits;
        memcpy(&bits, &volume, sizeof(bits));
        if (atomic_exchange(&gVolume[index], bits) != bits) {
            AudioObjectPropertyAddress changed[] = {
                {kAudioLevelControlPropertyScalarValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain},
                {kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain}
            };
            notify(object, 2, changed);
        }
    }
    return kAudioHardwareNoError;
}

static OSStatus start_io(AudioServerPlugInDriverRef driver, AudioObjectID device, UInt32 client) {
    (void)client;
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    int index = device_index(device);
    pthread_mutex_lock(&gState);
    UInt32 running = atomic_load(&gRunning[index]);
    if (running == UINT32_MAX) { pthread_mutex_unlock(&gState); return kAudioHardwareIllegalOperationError; }
    if (!atomic_load(&gRunning[0]) && !atomic_load(&gRunning[1]) &&
        !atomic_load(&gRunning[2]) && !atomic_load(&gRunning[3])) {
        atomic_store(&gAnchor, mach_absolute_time());
        atomic_fetch_add(&gSeed, 1);
    }
    if (is_mic(device) && !running) au_ring_discard(&gRing[pair_index(device)]);
    atomic_store(&gRunning[index], running + 1);
    pthread_mutex_unlock(&gState);
    return kAudioHardwareNoError;
}
static OSStatus stop_io(AudioServerPlugInDriverRef driver, AudioObjectID device, UInt32 client) {
    (void)client;
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    int index = device_index(device);
    pthread_mutex_lock(&gState);
    UInt32 running = atomic_load(&gRunning[index]);
    if (running) atomic_store(&gRunning[index], running - 1);
    pthread_mutex_unlock(&gState);
    return running ? kAudioHardwareNoError : kAudioHardwareIllegalOperationError;
}
static OSStatus zero_timestamp(AudioServerPlugInDriverRef driver, AudioObjectID device, UInt32 client,
                               Float64 *sampleTime, UInt64 *hostTime, UInt64 *seed) {
    (void)client;
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    if (!sampleTime || !hostTime || !seed || gTicksPerFrame <= 0) return kAudioHardwareIllegalOperationError;
    UInt64 anchor = atomic_load_explicit(&gAnchor, memory_order_acquire);
    UInt64 now = mach_absolute_time();
    double ticksPerPeriod = gTicksPerFrame * TimestampPeriod;
    UInt64 periods = (UInt64)((double)(now - anchor) / ticksPerPeriod);
    *sampleTime = (Float64)periods * TimestampPeriod;
    *hostTime = anchor + (UInt64)((double)periods * ticksPerPeriod);
    *seed = atomic_load_explicit(&gSeed, memory_order_acquire);
    return kAudioHardwareNoError;
}
static OSStatus will_do_io(AudioServerPlugInDriverRef driver, AudioObjectID device, UInt32 client,
                           UInt32 operation, Boolean *willDo, Boolean *inPlace) {
    (void)client;
    if (driver != DRIVER || !is_device(device)) return kAudioHardwareBadObjectError;
    if (!willDo || !inPlace) return kAudioHardwareIllegalOperationError;
    *willDo = (is_mic(device) && operation == kAudioServerPlugInIOOperationReadInput) ||
              (is_sink(device) && operation == kAudioServerPlugInIOOperationWriteMix);
    *inPlace = true;
    return kAudioHardwareNoError;
}
static OSStatus io_boundary(AudioServerPlugInDriverRef driver, AudioObjectID device, UInt32 client,
                            UInt32 operation, UInt32 frames, const AudioServerPlugInIOCycleInfo *cycle) {
    (void)client; (void)operation; (void)frames; (void)cycle;
    return driver == DRIVER && is_device(device) ? kAudioHardwareNoError : kAudioHardwareBadObjectError;
}
static OSStatus do_io(AudioServerPlugInDriverRef driver, AudioObjectID device, AudioObjectID stream,
                      UInt32 client, UInt32 operation, UInt32 frames,
                      const AudioServerPlugInIOCycleInfo *cycle, void *mainBuffer, void *secondaryBuffer) {
    (void)client; (void)cycle; (void)secondaryBuffer;
    if (driver != DRIVER || !is_device(device) || stream != device + 1) return kAudioHardwareBadObjectError;
    if (!mainBuffer && frames) return kAudioHardwareIllegalOperationError;
    int index = device_index(device);
    Float32 gain = atomic_load_explicit(&gMute[index], memory_order_relaxed) ? 0.0f : load_volume(index);
    if (is_sink(device) && operation == kAudioServerPlugInIOOperationWriteMix)
        au_ring_write_stereo(&gRing[pair_index(device)], mainBuffer, frames, gain);
    else if (is_mic(device) && operation == kAudioServerPlugInIOOperationReadInput)
        au_ring_read_mono(&gRing[pair_index(device)], mainBuffer, frames, gain);
    else return kAudioHardwareUnsupportedOperationError;
    return kAudioHardwareNoError;
}
static AudioServerPlugInDriverInterface gInterface = {
    ._reserved = NULL, .QueryInterface = query_interface, .AddRef = add_ref, .Release = release,
    .Initialize = initialize, .CreateDevice = create_device, .DestroyDevice = destroy_device,
    .AddDeviceClient = device_client, .RemoveDeviceClient = device_client,
    .PerformDeviceConfigurationChange = perform_change, .AbortDeviceConfigurationChange = abort_change,
    .HasProperty = has_property, .IsPropertySettable = is_settable,
    .GetPropertyDataSize = get_size, .GetPropertyData = get_data, .SetPropertyData = set_data,
    .StartIO = start_io, .StopIO = stop_io, .GetZeroTimeStamp = zero_timestamp,
    .WillDoIOOperation = will_do_io, .BeginIOOperation = io_boundary, .DoIOOperation = do_io,
    .EndIOOperation = io_boundary
};
