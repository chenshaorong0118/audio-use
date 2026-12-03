/* SPDX-License-Identifier: MIT
 * Exercise the actual interface without loading/installing a HAL bundle.
 */
#include "AudioUseVirtualAudio.c"
#include <assert.h>
#include <stdio.h>
#include <unistd.h>

static UInt32 notifications;
static UInt64 requested_action;
static AudioObjectID requested_device;
static OSStatus properties_changed(AudioServerPlugInHostRef host, AudioObjectID object,
                                    UInt32 count, const AudioObjectPropertyAddress *addresses) {
    (void)host;
    assert(valid_object(object) && count && addresses);
    notifications += count;
    return 0;
}
static OSStatus request_change(AudioServerPlugInHostRef host, AudioObjectID device,
                               UInt64 action, void *info) {
    (void)host; (void)info;
    requested_device = device;
    requested_action = action;
    return 0; /* Deliberately deferred, just as the real host may do. */
}
static const AudioServerPlugInHostInterface host = {
    .PropertiesChanged = properties_changed,
    .RequestDeviceConfigurationChange = request_change
};
static UInt32 read_address(AudioObjectID object, const AudioObjectPropertyAddress *a,
                           UInt32 capacity, void *data) {
    UInt32 size, used;
    Boolean writable;
    assert(gInterface.HasProperty(DRIVER, object, 0, a));
    assert(gInterface.IsPropertySettable(DRIVER, object, 0, a, &writable) == 0);
    assert(gInterface.GetPropertyDataSize(DRIVER, object, 0, a, 0, NULL, &size) == 0);
    assert(size <= capacity);
    assert(gInterface.GetPropertyData(DRIVER, object, 0, a, 0, NULL, capacity, &used, data) == 0);
    assert(used == size);
    return used;
}
static UInt32 read_property(AudioObjectID object, AudioObjectPropertySelector selector,
                            AudioObjectPropertyScope scope, UInt32 capacity, void *data) {
    AudioObjectPropertyAddress a = {selector, scope, kAudioObjectPropertyElementMain};
    return read_address(object, &a, capacity, data);
}
static UInt32 read_uint(AudioObjectID object, AudioObjectPropertySelector selector,
                        AudioObjectPropertyScope scope) {
    UInt32 value;
    read_property(object, selector, scope, sizeof(value), &value);
    return value;
}
static void write_address(AudioObjectID object, const AudioObjectPropertyAddress *a,
                           UInt32 size, const void *value) {
    Boolean writable = false;
    assert(gInterface.IsPropertySettable(DRIVER, object, 0, a, &writable) == 0 && writable);
    assert(gInterface.SetPropertyData(DRIVER, object, 0, a, 0, NULL, size, value) == 0);
}
static void write_property(AudioObjectID object, AudioObjectPropertySelector selector,
                            UInt32 size, const void *value) {
    AudioObjectPropertyAddress a = {selector, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
    write_address(object, &a, size, value);
}
static UInt32 read_only_address(AudioObjectID object, const AudioObjectPropertyAddress *a,
                                UInt32 capacity, void *data) {
    UInt32 size = read_address(object, a, capacity, data);
    Boolean writable = true;
    assert(gInterface.IsPropertySettable(DRIVER, object, 0, a, &writable) == 0 && !writable);
    assert(gInterface.SetPropertyData(DRIVER, object, 0, a, 0, NULL, size, data) == kAudioHardwareUnsupportedOperationError);
    return size;
}
static void assert_unknown_address(AudioObjectID object, const AudioObjectPropertyAddress *a) {
    UInt32 value = 0, size;
    Boolean writable;
    assert(!gInterface.HasProperty(DRIVER, object, 0, a));
    assert(gInterface.IsPropertySettable(DRIVER, object, 0, a, &writable) == kAudioHardwareUnknownPropertyError);
    assert(gInterface.GetPropertyDataSize(DRIVER, object, 0, a, 0, NULL, &size) == kAudioHardwareUnknownPropertyError);
    assert(gInterface.GetPropertyData(DRIVER, object, 0, a, 0, NULL, sizeof(value), &size, &value) == kAudioHardwareUnknownPropertyError);
    assert(gInterface.SetPropertyData(DRIVER, object, 0, a, 0, NULL, sizeof(value), &value) == kAudioHardwareUnknownPropertyError);
}
static void assert_format(AudioObjectID object, const AudioStreamBasicDescription *format) {
    UInt32 channels = (object == Mic || object == MicStream || object == VoiceMic || object == VoiceMicStream) ? 1 : 2;
    assert(format->mSampleRate == 48000.0 && format->mFormatID == kAudioFormatLinearPCM);
    assert(format->mFormatFlags == (kAudioFormatFlagIsFloat | kAudioFormatFlagsNativeEndian | kAudioFormatFlagIsPacked));
    assert(format->mBitsPerChannel == 32 && format->mChannelsPerFrame == channels);
    assert(format->mBytesPerPacket == channels * sizeof(Float32) && format->mFramesPerPacket == 1);
    assert(format->mBytesPerFrame == channels * sizeof(Float32));
}
static void test_metadata(void) {
    AudioObjectID ids[4];
    assert(read_property(1, kAudioPlugInPropertyDeviceList, kAudioObjectPropertyScopeGlobal,
                          sizeof(ids), ids) == 4 * sizeof(AudioObjectID));
    assert(ids[0] == Mic && ids[1] == Sink && ids[2] == VoiceMic && ids[3] == VoiceSink);
    assert(read_property(1, kAudioObjectPropertyOwnedObjects, kAudioObjectPropertyScopeGlobal,
                         sizeof(ids), ids) == sizeof(ids));
    assert(ids[0] == Mic && ids[1] == Sink && ids[2] == VoiceMic && ids[3] == VoiceSink);
    AudioObjectPropertyAddress owned = {kAudioObjectPropertyOwnedObjects, kAudioObjectPropertyScopeGlobal, 0};
    AudioClassID deviceClass = kAudioDeviceClassID;
    UInt32 listSize, listUsed;
    assert(gInterface.GetPropertyDataSize(DRIVER, 1, 0, &owned, sizeof(deviceClass), &deviceClass, &listSize) == 0);
    assert(listSize == sizeof(ids));
    assert(gInterface.GetPropertyData(DRIVER, 1, 0, &owned, sizeof(deviceClass), &deviceClass,
                                     sizeof(ids), &listUsed, ids) == 0 && listUsed == sizeof(ids));
    assert(ids[0] == Mic && ids[1] == Sink && ids[2] == VoiceMic && ids[3] == VoiceSink);
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        AudioObjectPropertyScope active = scope_for(device);
        AudioObjectPropertyScope opposite = is_mic(device) ? kAudioObjectPropertyScopeOutput : kAudioObjectPropertyScopeInput;
        assert(read_property(device, kAudioDevicePropertyStreams, active, sizeof(ids), ids) == sizeof(AudioObjectID));
        assert(ids[0] == device + 1);
        assert(read_property(device, kAudioDevicePropertyStreams, opposite, sizeof(ids), ids) == 0);
        AudioBufferList buffers;
        assert(read_property(device, kAudioDevicePropertyStreamConfiguration, active, sizeof(buffers), &buffers) == sizeof(buffers));
        assert(buffers.mNumberBuffers == 1 && buffers.mBuffers[0].mNumberChannels == channels_for(device));
        assert(buffers.mBuffers[0].mData == NULL && buffers.mBuffers[0].mDataByteSize == 0);
        assert(read_property(device, kAudioDevicePropertyStreamConfiguration, opposite, sizeof(buffers), &buffers) == offsetof(AudioBufferList, mBuffers));
        assert(buffers.mNumberBuffers == 0);
        assert(read_uint(device, kAudioDevicePropertyTransportType, kAudioObjectPropertyScopeGlobal) == kAudioDeviceTransportTypeUSB);
        assert(read_uint(device, kAudioDevicePropertyDeviceCanBeDefaultDevice, active) == 1);
        assert(read_uint(device, kAudioDevicePropertyDeviceCanBeDefaultDevice, opposite) == 0);
        assert(read_uint(device, kAudioDevicePropertyDeviceCanBeDefaultSystemDevice, active) == 0);
        assert(read_uint(device, kAudioDevicePropertySafetyOffset, active) == 64);
        assert(read_uint(device, kAudioDevicePropertyLatency, active) == 0);
        assert(read_uint(device, kAudioDevicePropertyIsHidden, kAudioObjectPropertyScopeGlobal) == 0);
        assert(read_uint(device, kAudioDevicePropertyClockDomain, kAudioObjectPropertyScopeGlobal) == 1);
        assert(read_uint(device, kAudioDevicePropertyClockIsStable, kAudioObjectPropertyScopeGlobal) == 1);
        assert(read_uint(device, kAudioDevicePropertyZeroTimeStampPeriod, kAudioObjectPropertyScopeGlobal) == TimestampPeriod);
        Float64 rate;
        read_property(device, kAudioDevicePropertyNominalSampleRate, kAudioObjectPropertyScopeGlobal, sizeof(rate), &rate);
        assert(rate == 48000.0);
        AudioValueRange range;
        read_property(device, kAudioDevicePropertyAvailableNominalSampleRates, kAudioObjectPropertyScopeGlobal, sizeof(range), &range);
        assert(range.mMinimum == 48000 && range.mMaximum == 48000);
        read_property(device, kAudioDevicePropertyBufferFrameSizeRange, kAudioObjectPropertyScopeGlobal, sizeof(range), &range);
        assert(range.mMinimum == 64 && range.mMaximum == 4096);
        assert(read_uint(device, kAudioDevicePropertyBufferFrameSize, kAudioObjectPropertyScopeGlobal) == 512);
        UInt32 stereo[2];
        read_property(device, kAudioDevicePropertyPreferredChannelsForStereo, active, sizeof(stereo), stereo);
        assert(stereo[0] == 1 && stereo[1] == channels_for(device));
        AudioChannelLayout layout;
        read_property(device, kAudioDevicePropertyPreferredChannelLayout, active, sizeof(layout), &layout);
        assert(layout.mChannelLayoutTag == (is_mic(device) ? kAudioChannelLayoutTag_Mono : kAudioChannelLayoutTag_Stereo));
        AudioStreamBasicDescription format;
        read_property(device + 1, kAudioStreamPropertyPhysicalFormat, kAudioObjectPropertyScopeGlobal, sizeof(format), &format);
        assert(format.mSampleRate == 48000 && format.mChannelsPerFrame == channels_for(device));
        assert(format.mBytesPerFrame == channels_for(device) * 4 && format.mBitsPerChannel == 32);
        write_property(device + 1, kAudioStreamPropertyPhysicalFormat, sizeof(format), &format);
        format.mSampleRate = 44100;
        AudioObjectPropertyAddress a = {kAudioStreamPropertyPhysicalFormat, kAudioObjectPropertyScopeGlobal, 0};
        assert(gInterface.SetPropertyData(DRIVER, device + 1, 0, &a, 0, NULL, sizeof(format), &format) == kAudioDeviceUnsupportedFormatError);
        Boolean willDo, inPlace;
        assert(gInterface.WillDoIOOperation(DRIVER, device, 0, kAudioServerPlugInIOOperationReadInput, &willDo, &inPlace) == 0);
        assert(willDo == (is_mic(device)) && inPlace);
        assert(gInterface.WillDoIOOperation(DRIVER, device, 0, kAudioServerPlugInIOOperationWriteMix, &willDo, &inPlace) == 0);
        assert(willDo == (is_sink(device)) && inPlace);
    }
    for (AudioObjectID object = 1; object <= VoiceSinkMute; ++object) {
        CFStringRef name;
        read_property(object, kAudioObjectPropertyName, kAudioObjectPropertyScopeGlobal, sizeof(name), &name);
        assert(CFGetTypeID(name) == CFStringGetTypeID());
        CFRelease(name);
        read_property(object, kAudioObjectPropertyOwnedObjects, kAudioObjectPropertyScopeGlobal, sizeof(ids), ids);
        assert(read_uint(object, kAudioObjectPropertyClass, kAudioObjectPropertyScopeGlobal) == class_for(object));
        assert(read_uint(object, kAudioObjectPropertyBaseClass, kAudioObjectPropertyScopeGlobal) == base_class_for(object));
        assert(read_uint(object, kAudioObjectPropertyOwner, kAudioObjectPropertyScopeGlobal) ==
               (object == 1 ? kAudioObjectUnknown : is_device(object) ? 1 : device_for(object)));
    }
    AudioObjectPropertyAddress a = {kAudioPlugInPropertyTranslateUIDToDevice, kAudioObjectPropertyScopeGlobal, 0};
    UInt32 used;
    AudioObjectID translated;
    const struct { AudioObjectID device; CFStringRef name, uid, model; } expected[] = {
        {Mic, CFSTR("AudioUse Virtual Mic"), CFSTR("AudioUseVirtualMic_UID"), CFSTR("AudioUseVirtualMic_ModelUID")},
        {Sink, CFSTR("AudioUse Virtual Sink"), CFSTR("AudioUseVirtualSink_UID"), CFSTR("AudioUseVirtualSink_ModelUID")},
        {VoiceMic, CFSTR("AudioUse Voice Mic"), CFSTR("AudioUseVoiceMic_UID"), CFSTR("AudioUseVoiceMic_ModelUID")},
        {VoiceSink, CFSTR("AudioUse Voice Sink"), CFSTR("AudioUseVoiceSink_UID"), CFSTR("AudioUseVoiceSink_ModelUID")}
    };
    for (size_t i = 0; i < sizeof(expected) / sizeof(expected[0]); ++i) {
        assert(gInterface.GetPropertyData(DRIVER, 1, 0, &a, sizeof(CFStringRef), &expected[i].uid,
                                         sizeof(translated), &used, &translated) == 0);
        assert(translated == expected[i].device && used == sizeof(translated));
        const AudioObjectPropertySelector selectors[] = {
            kAudioObjectPropertyName, kAudioDevicePropertyDeviceUID, kAudioDevicePropertyModelUID
        };
        const CFStringRef strings[] = {expected[i].name, expected[i].uid, expected[i].model};
        for (size_t j = 0; j < sizeof(selectors) / sizeof(selectors[0]); ++j) {
            CFStringRef value;
            read_property(expected[i].device, selectors[j], kAudioObjectPropertyScopeGlobal, sizeof(value), &value);
            assert(CFEqual(value, strings[j]));
            CFRelease(value);
        }
    }
    CFStringRef unknown = CFSTR("unknown");
    assert(gInterface.GetPropertyData(DRIVER, 1, 0, &a, sizeof(unknown), &unknown,
                                     sizeof(translated), &used, &translated) == 0 && translated == kAudioObjectUnknown);
    a.mSelector = 'nope';
    assert(!gInterface.HasProperty(DRIVER, Mic, 0, &a));
    assert(gInterface.GetPropertyDataSize(DRIVER, Mic, 0, &a, 0, NULL, &used) == kAudioHardwareUnknownPropertyError);
    assert(gInterface.GetPropertyData(DRIVER, Mic, 0, &a, 0, NULL, sizeof(translated), &used, &translated) == kAudioHardwareUnknownPropertyError);
    a.mSelector = kAudioDevicePropertyDeviceUID;
    assert(gInterface.GetPropertyData(DRIVER, Mic, 0, &a, 0, NULL, 1, &used, &translated) == kAudioHardwareBadPropertySizeError);
}
static void test_configuration(void) {
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        UInt32 frames = 1024;
        write_property(device, kAudioDevicePropertyBufferFrameSize, sizeof(frames), &frames);
        assert(requested_device == device && requested_action == frames);
        assert(read_uint(device, kAudioDevicePropertyBufferFrameSize, kAudioObjectPropertyScopeGlobal) == 512);
        assert(gInterface.AbortDeviceConfigurationChange(DRIVER, device, requested_action, NULL) == 0);
        assert(read_uint(device, kAudioDevicePropertyBufferFrameSize, kAudioObjectPropertyScopeGlobal) == 512);
        assert(gInterface.PerformDeviceConfigurationChange(DRIVER, device, requested_action, NULL) == 0);
        for (AudioObjectID other = Mic; other <= VoiceSink; other += 4)
            assert(read_uint(other, kAudioDevicePropertyBufferFrameSize, kAudioObjectPropertyScopeGlobal) ==
                   (other == device ? frames : 512));
        assert(gInterface.PerformDeviceConfigurationChange(DRIVER, device, 512, NULL) == 0);
    }
}
static void test_device_scopes(void) {
    const AudioObjectPropertyScope scopes[] = {
        kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyScopeInput,
        kAudioObjectPropertyScopeOutput, kAudioObjectPropertyScopeWildcard
    };
    const AudioObjectPropertyElement elements[] = {kAudioObjectPropertyElementMain, kAudioObjectPropertyElementWildcard};
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        for (size_t s = 0; s < sizeof(scopes) / sizeof(scopes[0]); ++s) {
            for (size_t e = 0; e < sizeof(elements) / sizeof(elements[0]); ++e) {
                AudioObjectPropertyAddress a = {kAudioDevicePropertyBufferFrameSize, scopes[s], elements[e]};
                Boolean active = scopes[s] != (is_mic(device) ? kAudioObjectPropertyScopeOutput : kAudioObjectPropertyScopeInput);
                UInt32 original, frames = 256 + (UInt32)(s * 128 + e * 64);
                read_address(device, &a, sizeof(original), &original);
                /* The host must approve the change before any scope sees it. */
                requested_device = kAudioObjectUnknown;
                requested_action = 0;
                write_address(device, &a, sizeof(frames), &frames);
                assert(requested_device == device && requested_action == frames);
                assert(read_uint(device, a.mSelector, scopes[s]) == original);
                assert(gInterface.PerformDeviceConfigurationChange(DRIVER, device, requested_action, NULL) == 0);
                for (size_t i = 0; i < sizeof(scopes) / sizeof(scopes[0]); ++i)
                    assert(read_uint(device, a.mSelector, scopes[i]) == frames);
                UInt32 invalidFrames = MinFrames - 1;
                assert(gInterface.SetPropertyData(DRIVER, device, 0, &a, 0, NULL, sizeof(invalidFrames), &invalidFrames) == kAudioHardwareIllegalOperationError);
                invalidFrames = MaxFrames + 1;
                assert(gInterface.SetPropertyData(DRIVER, device, 0, &a, 0, NULL, sizeof(invalidFrames), &invalidFrames) == kAudioHardwareIllegalOperationError);
                assert(gInterface.SetPropertyData(DRIVER, device, 0, &a, 0, NULL, sizeof(frames) - 1, &frames) == kAudioHardwareBadPropertySizeError);

                AudioValueRange range;
                a.mSelector = kAudioDevicePropertyBufferFrameSizeRange;
                read_only_address(device, &a, sizeof(range), &range);
                assert(range.mMinimum == MinFrames && range.mMaximum == MaxFrames);
                a.mSelector = kAudioDevicePropertyAvailableNominalSampleRates;
                read_only_address(device, &a, sizeof(range), &range);
                assert(range.mMinimum == 48000.0 && range.mMaximum == 48000.0);
                a.mSelector = kAudioDevicePropertyNominalSampleRate;
                Float64 rate;
                read_address(device, &a, sizeof(rate), &rate);
                assert(rate == 48000.0);
                requested_device = kAudioObjectUnknown;
                write_address(device, &a, sizeof(rate), &rate);
                assert(requested_device == kAudioObjectUnknown); /* Fixed-rate writes are no-ops. */
                const Float64 invalidRates[] = {44100.0, 0.0, NAN, INFINITY};
                for (size_t i = 0; i < sizeof(invalidRates) / sizeof(invalidRates[0]); ++i)
                    assert(gInterface.SetPropertyData(DRIVER, device, 0, &a, 0, NULL, sizeof(rate), &invalidRates[i]) == kAudioHardwareIllegalOperationError);
                assert(gInterface.SetPropertyData(DRIVER, device, 0, &a, 0, NULL, sizeof(rate) - 1, &rate) == kAudioHardwareBadPropertySizeError);
                read_address(device, &a, sizeof(rate), &rate);
                assert(rate == 48000.0);

                const struct { AudioObjectPropertySelector selector; UInt32 value; } values[] = {
                    {kAudioDevicePropertySafetyOffset, active ? 64 : 0},
                    {kAudioDevicePropertyLatency, 0}, {kAudioDevicePropertyDeviceIsRunning, 0},
                    {kAudioDevicePropertyDeviceIsAlive, 1}, {kAudioDevicePropertyTransportType, kAudioDeviceTransportTypeUSB},
                    {kAudioDevicePropertyZeroTimeStampPeriod, TimestampPeriod}, {kAudioDevicePropertyClockDomain, 1},
                    {kAudioDevicePropertyClockIsStable, 1}, {kAudioDevicePropertyIsHidden, 0}
                };
                for (size_t i = 0; i < sizeof(values) / sizeof(values[0]); ++i) {
                    UInt32 value;
                    a.mSelector = values[i].selector;
                    read_only_address(device, &a, sizeof(value), &value);
                    assert(value == values[i].value);
                }
                const AudioObjectPropertySelector strings[] = {kAudioDevicePropertyDeviceUID, kAudioDevicePropertyModelUID};
                for (size_t i = 0; i < sizeof(strings) / sizeof(strings[0]); ++i) {
                    CFStringRef value;
                    a.mSelector = strings[i];
                    read_only_address(device, &a, sizeof(value), &value);
                    CFStringRef expected = i == 0 ? uid_for(device) :
                        model_uid_for(device);
                    assert(CFEqual(value, expected));
                    CFRelease(value);
                }
                AudioBufferList buffers;
                a.mSelector = kAudioDevicePropertyStreamConfiguration;
                UInt32 size = read_only_address(device, &a, sizeof(buffers), &buffers);
                assert(size == offsetof(AudioBufferList, mBuffers) + (active ? sizeof(AudioBuffer) : 0));
                assert(buffers.mNumberBuffers == (active ? 1 : 0));
                if (active) {
                    assert(buffers.mBuffers[0].mNumberChannels == channels_for(device));
                    assert(buffers.mBuffers[0].mDataByteSize == 0 && buffers.mBuffers[0].mData == NULL);
                }
                const AudioObjectPropertySelector lists[] = {
                    kAudioDevicePropertyStreams, kAudioObjectPropertyControlList, kAudioObjectPropertyOwnedObjects
                };
                for (size_t i = 0; i < sizeof(lists) / sizeof(lists[0]); ++i) {
                    AudioObjectID ids[4];
                    a.mSelector = lists[i];
                    UInt32 count = read_only_address(device, &a, sizeof(ids), ids) / sizeof(AudioObjectID);
                    assert(count == (active ? i + 1 : 0));
                    for (UInt32 j = 0; j < count; ++j)
                        assert(ids[j] == device + j + (i == 1 ? 2 : 1));
                }
            }
        }
    }
}
static void test_stream_scopes(void) {
    const AudioObjectPropertyElement elements[] = {kAudioObjectPropertyElementMain, kAudioObjectPropertyElementWildcard};
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        AudioObjectID stream = device + 1;
        const AudioObjectPropertyScope scopes[] = {
            kAudioObjectPropertyScopeGlobal, scope_for(device), kAudioObjectPropertyScopeWildcard
        };
        const AudioObjectPropertySelector formats[] = {
            kAudioStreamPropertyVirtualFormat, kAudioStreamPropertyPhysicalFormat, kAudioDevicePropertyStreamFormat
        };
        for (size_t e = 0; e < sizeof(elements) / sizeof(elements[0]); ++e) {
            for (size_t s = 0; s < sizeof(scopes) / sizeof(scopes[0]); ++s) {
                AudioObjectPropertyAddress a = {0, scopes[s], elements[e]};
                for (size_t i = 0; i < sizeof(formats) / sizeof(formats[0]); ++i) {
                    AudioObjectID object = i == 2 ? device : stream;
                    a.mSelector = formats[i];
                    AudioStreamBasicDescription format;
                    read_address(object, &a, sizeof(format), &format);
                    assert_format(object, &format);
                    write_address(object, &a, sizeof(format), &format);
                    assert(gInterface.SetPropertyData(DRIVER, object, 0, &a, 0, NULL, sizeof(format) - 1, &format) == kAudioHardwareBadPropertySizeError);
                    format.mSampleRate = 44100.0;
                    assert(gInterface.SetPropertyData(DRIVER, object, 0, &a, 0, NULL, sizeof(format), &format) == kAudioDeviceUnsupportedFormatError);
                    format = format_for(object);
                    format.mChannelsPerFrame = channels_for(object) + 1;
                    assert(gInterface.SetPropertyData(DRIVER, object, 0, &a, 0, NULL, sizeof(format), &format) == kAudioDeviceUnsupportedFormatError);
                    read_address(object, &a, sizeof(format), &format);
                    assert_format(object, &format);
                }
                const AudioObjectPropertySelector available[] = {
                    kAudioStreamPropertyAvailableVirtualFormats, kAudioStreamPropertyAvailablePhysicalFormats
                };
                for (size_t i = 0; i < sizeof(available) / sizeof(available[0]); ++i) {
                    a.mSelector = available[i];
                    AudioStreamRangedDescription format;
                    read_only_address(stream, &a, sizeof(format), &format);
                    assert_format(stream, &format.mFormat);
                    assert(format.mSampleRateRange.mMinimum == 48000.0 && format.mSampleRateRange.mMaximum == 48000.0);
                }
                const struct { AudioObjectPropertySelector selector; UInt32 value; } values[] = {
                    {kAudioStreamPropertyDirection, is_mic(device)}, {kAudioStreamPropertyLatency, 0},
                    {kAudioStreamPropertyIsActive, 1}, {kAudioStreamPropertyStartingChannel, 1},
                    {kAudioStreamPropertyTerminalType, is_mic(device) ? kAudioStreamTerminalTypeMicrophone : kAudioStreamTerminalTypeSpeaker}
                };
                for (size_t i = 0; i < sizeof(values) / sizeof(values[0]); ++i) {
                    a.mSelector = values[i].selector;
                    UInt32 value;
                    read_only_address(stream, &a, sizeof(value), &value);
                    assert(value == values[i].value);
                }
            }
            const AudioObjectPropertySelector selectors[] = {
                kAudioStreamPropertyVirtualFormat, kAudioStreamPropertyPhysicalFormat,
                kAudioStreamPropertyAvailableVirtualFormats, kAudioStreamPropertyAvailablePhysicalFormats,
                kAudioStreamPropertyDirection, kAudioStreamPropertyLatency, kAudioStreamPropertyIsActive,
                kAudioStreamPropertyStartingChannel, kAudioStreamPropertyTerminalType, kAudioDevicePropertyStreamFormat
            };
            for (size_t i = 0; i < sizeof(selectors) / sizeof(selectors[0]); ++i) {
                AudioObjectID object = i == 9 ? device : stream;
                AudioObjectPropertyAddress a = {selectors[i], is_mic(device) ? kAudioObjectPropertyScopeOutput : kAudioObjectPropertyScopeInput, elements[e]};
                assert_unknown_address(object, &a);
                a.mScope = 'nope';
                assert_unknown_address(object, &a);
                a.mScope = scopes[0];
                a.mElement = 1;
                assert_unknown_address(object, &a);
            }
        }
    }
}
static void test_pair_io_and_clock(AudioObjectID mic, AudioObjectID sink) {
    AudioServerPlugInClientInfo clients[2] = {{.mClientID = 10}, {.mClientID = 11}};
    for (int i = 0; i < 2; ++i) {
        assert(gInterface.AddDeviceClient(DRIVER, mic, &clients[i]) == 0);
        assert(gInterface.StartIO(DRIVER, mic, clients[i].mClientID) == 0);
        assert(gInterface.StartIO(DRIVER, sink, clients[i].mClientID) == 0);
    }
    assert(atomic_load(&gRunning[device_index(mic)]) == 2 && atomic_load(&gRunning[device_index(sink)]) == 2);
    Float64 sample1, sample2;
    UInt64 host1, host2, seed1, seed2;
    assert(gInterface.GetZeroTimeStamp(DRIVER, mic, 10, &sample1, &host1, &seed1) == 0);
    usleep(360000); /* Cross a real 16384-frame / 48kHz clock period. */
    assert(gInterface.GetZeroTimeStamp(DRIVER, sink, 11, &sample2, &host2, &seed2) == 0);
    assert(sample2 > sample1 && host2 > host1 && seed1 == seed2);
    assert(fabs((double)(host2 - host1) / (sample2 - sample1) - gTicksPerFrame) < 1.0);
    const AudioServerPlugInIOCycleInfo cycle = {0};
    Float32 output[128], input[64];
    for (int i = 0; i < 64; ++i) { output[2 * i] = 0.25f; output[2 * i + 1] = 0.75f; }
    Float32 gain = 0.5f;
    write_property(sink + 2, kAudioLevelControlPropertyScalarValue, sizeof(gain), &gain);
    write_property(mic + 2, kAudioLevelControlPropertyScalarValue, sizeof(gain), &gain);
    assert(gInterface.DoIOOperation(DRIVER, sink, sink + 1, 10, kAudioServerPlugInIOOperationWriteMix, 64, &cycle, output, NULL) == 0);
    assert(gInterface.DoIOOperation(DRIVER, mic, mic + 1, 10, kAudioServerPlugInIOOperationReadInput, 64, &cycle, input, NULL) == 0);
    for (int i = 0; i < 64; ++i) assert(input[i] == 0.125f);
    for (AudioObjectID mute = mic + 3; mute <= sink + 3; mute += sink - mic) {
        UInt32 value = 1;
        write_property(mute, kAudioBooleanControlPropertyValue, sizeof(value), &value);
        assert(gInterface.DoIOOperation(DRIVER, sink, sink + 1, 10, kAudioServerPlugInIOOperationWriteMix, 64, &cycle, output, NULL) == 0);
        assert(gInterface.DoIOOperation(DRIVER, mic, mic + 1, 10, kAudioServerPlugInIOOperationReadInput, 64, &cycle, input, NULL) == 0);
        for (int i = 0; i < 64; ++i) assert(input[i] == 0);
        value = 0;
        write_property(mute, kAudioBooleanControlPropertyValue, sizeof(value), &value);
    }
    Float32 db = -6.0f;
    write_property(mic + 2, kAudioLevelControlPropertyDecibelValue, sizeof(db), &db);
    Float32 returned;
    read_property(mic + 2, kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal, sizeof(returned), &returned);
    assert(fabsf(returned - db) < 0.0001f && notifications >= 8);
    assert(gInterface.StopIO(DRIVER, mic, 10) == 0);
    assert(gInterface.StopIO(DRIVER, sink, 10) == 0);
    assert(read_uint(mic, kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal) == 1);
    assert(read_uint(sink, kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal) == 1);
    assert(gInterface.StopIO(DRIVER, mic, 11) == 0);
    assert(gInterface.StopIO(DRIVER, sink, 11) == 0);
    assert(gInterface.StopIO(DRIVER, mic, 11) == kAudioHardwareIllegalOperationError);
    assert(read_uint(sink, kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal) == 0);
    assert(gInterface.StartIO(DRIVER, sink, 10) == 0);
    assert(gInterface.DoIOOperation(DRIVER, sink, sink + 1, 10, kAudioServerPlugInIOOperationWriteMix, 64, &cycle, output, NULL) == 0);
    assert(gInterface.StartIO(DRIVER, mic, 10) == 0); /* Discards pre-session audio. */
    assert(gInterface.DoIOOperation(DRIVER, mic, mic + 1, 10, kAudioServerPlugInIOOperationReadInput, 64, &cycle, input, NULL) == 0);
    for (int i = 0; i < 64; ++i) assert(input[i] == 0);
    assert(gInterface.GetZeroTimeStamp(DRIVER, mic, 10, &sample2, &host2, &seed2) == 0 && seed2 != seed1);
    assert(gInterface.StopIO(DRIVER, mic, 10) == 0);
    assert(gInterface.StopIO(DRIVER, sink, 10) == 0);
    for (int i = 0; i < 2; ++i) assert(gInterface.RemoveDeviceClient(DRIVER, mic, &clients[i]) == 0);
}
static void pair_write(AudioObjectID sink, Float32 sample) {
    const AudioServerPlugInIOCycleInfo cycle = {0};
    Float32 stereo[128];
    for (size_t i = 0; i < sizeof(stereo) / sizeof(stereo[0]); ++i) stereo[i] = sample;
    assert(gInterface.DoIOOperation(DRIVER, sink, sink + 1, 10,
        kAudioServerPlugInIOOperationWriteMix, 64, &cycle, stereo, NULL) == 0);
}
static void assert_pair_read(AudioObjectID mic, Float32 expected) {
    const AudioServerPlugInIOCycleInfo cycle = {0};
    Float32 mono[64];
    assert(gInterface.DoIOOperation(DRIVER, mic, mic + 1, 10,
        kAudioServerPlugInIOOperationReadInput, 64, &cycle, mono, NULL) == 0);
    for (size_t i = 0; i < sizeof(mono) / sizeof(mono[0]); ++i) assert(mono[i] == expected);
}
static void test_dual_pair_isolation(void) {
    /* Reset through HAL controls; earlier per-pair tests changed the gains. */
    Float32 unity = 1.0f, half = 0.5f;
    UInt32 unmuted = 0, muted = 1;
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        write_property(device + 2, kAudioLevelControlPropertyScalarValue, sizeof(unity), &unity);
        write_property(device + 3, kAudioBooleanControlPropertyValue, sizeof(unmuted), &unmuted);
    }
    /* Starting group 0 while only group 1 is running must preserve the clock. */
    assert(gInterface.StartIO(DRIVER, VoiceSink, 10) == 0);
    UInt64 anchor = atomic_load(&gAnchor), seed = atomic_load(&gSeed);
    assert(gInterface.StartIO(DRIVER, VoiceMic, 10) == 0);
    assert(gInterface.StartIO(DRIVER, Mic, 10) == 0);
    assert(gInterface.StartIO(DRIVER, Sink, 10) == 0);
    assert(atomic_load(&gAnchor) == anchor && atomic_load(&gSeed) == seed);
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4) {
        Float64 sample;
        UInt64 hostTime, deviceSeed;
        assert(gInterface.GetZeroTimeStamp(DRIVER, device, 10, &sample, &hostTime, &deviceSeed) == 0);
        assert(deviceSeed == seed && hostTime >= anchor && sample >= 0);
    }
    pair_write(Sink, 0.5f);
    pair_write(VoiceSink, -0.25f);
    assert_pair_read(Mic, 0.5f);
    assert_pair_read(VoiceMic, -0.25f);
    assert_pair_read(Mic, 0.0f);
    assert_pair_read(VoiceMic, 0.0f);

    pair_write(Sink, 0.5f);
    assert(gInterface.StopIO(DRIVER, VoiceMic, 10) == 0);
    pair_write(VoiceSink, -0.25f);
    assert(gInterface.StartIO(DRIVER, VoiceMic, 10) == 0);
    assert(au_ring_queued(&gRing[0]) == 64 && au_ring_queued(&gRing[1]) == 0);
    assert_pair_read(Mic, 0.5f);
    assert_pair_read(VoiceMic, 0.0f);
    assert(atomic_load(&gAnchor) == anchor && atomic_load(&gSeed) == seed);

    pair_write(VoiceSink, -0.25f);
    assert(gInterface.StopIO(DRIVER, Mic, 10) == 0);
    pair_write(Sink, 0.5f);
    assert(gInterface.StartIO(DRIVER, Mic, 10) == 0);
    assert_pair_read(Mic, 0.0f);
    assert_pair_read(VoiceMic, -0.25f);

    /* An additional mic client must not discard its group's unread samples. */
    pair_write(VoiceSink, -0.25f);
    assert(gInterface.StartIO(DRIVER, VoiceMic, 11) == 0);
    assert_pair_read(VoiceMic, -0.25f);
    assert(gInterface.StopIO(DRIVER, VoiceMic, 11) == 0);

    for (AudioObjectID device = VoiceMic; device <= VoiceSink; device += 4) {
        write_property(device + 2, kAudioLevelControlPropertyScalarValue, sizeof(half), &half);
        pair_write(Sink, 0.5f);
        pair_write(VoiceSink, -0.25f);
        assert_pair_read(Mic, 0.5f);
        assert_pair_read(VoiceMic, -0.125f);
        write_property(device + 3, kAudioBooleanControlPropertyValue, sizeof(muted), &muted);
        pair_write(Sink, 0.5f);
        pair_write(VoiceSink, -0.25f);
        assert_pair_read(Mic, 0.5f);
        assert_pair_read(VoiceMic, 0.0f);
        for (AudioObjectID original = Mic; original <= Sink; original += 4) {
            Float32 gain;
            read_property(original + 2, kAudioLevelControlPropertyScalarValue,
                          kAudioObjectPropertyScopeGlobal, sizeof(gain), &gain);
            assert(gain == unity);
            assert(read_uint(original + 3, kAudioBooleanControlPropertyValue, kAudioObjectPropertyScopeGlobal) == 0);
        }
        write_property(device + 3, kAudioBooleanControlPropertyValue, sizeof(unmuted), &unmuted);
        write_property(device + 2, kAudioLevelControlPropertyScalarValue, sizeof(unity), &unity);
    }
    for (AudioObjectID device = Mic; device <= VoiceSink; device += 4)
        assert(gInterface.StopIO(DRIVER, device, 10) == 0);
}
int main(void) {
    assert(AudioUse_Create(NULL, kAudioServerPlugInTypeUUID) == DRIVER);
    assert(AudioUse_Create(NULL, IUnknownUUID) == NULL);
    LPVOID queried = NULL;
    assert(gInterface.QueryInterface(DRIVER, CFUUIDGetUUIDBytes(kAudioServerPlugInDriverInterfaceUUID), &queried) == S_OK && queried == DRIVER);
    assert(gInterface.Release(DRIVER) >= 1);
    assert(gInterface.Initialize(DRIVER, &host) == 0);
    test_metadata();
    test_configuration();
    test_device_scopes();
    test_stream_scopes();
    test_pair_io_and_clock(Mic, Sink);
    test_pair_io_and_clock(VoiceMic, VoiceSink);
    test_dual_pair_isolation();
    puts("test_driver: passed (HAL metadata, device/stream scopes and wildcards, configuration, controls, multi-client IO, shared advancing clock, dual-pair isolation)");
    return 0;
}
