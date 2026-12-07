"""Small, standard-library-only CoreAudio HAL property bindings.

Frameworks are loaded when a HAL is constructed, never at import time.
"""

from __future__ import annotations

import ctypes as C


class AudioPropertyAddress(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


def ca_property(selector: bytes, scope: bytes = b"glob") -> AudioPropertyAddress:
    return AudioPropertyAddress(int.from_bytes(selector, "big"), int.from_bytes(scope, "big"), 0)


class CoreAudioHAL:
    def __init__(self):
        self.audio = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        self.cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        args = [C.c_uint32, C.POINTER(AudioPropertyAddress), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32)]
        self.audio.AudioObjectGetPropertyDataSize.argtypes = args
        self.audio.AudioObjectGetPropertyDataSize.restype = C.c_int32
        self.audio.AudioObjectGetPropertyData.argtypes = [*args, C.c_void_p]
        self.audio.AudioObjectGetPropertyData.restype = C.c_int32
        # Read-only test doubles may expose only the two getters above.
        has = getattr(self.audio, "AudioObjectHasProperty", None)
        if has is not None:
            has.argtypes, has.restype = [C.c_uint32, C.POINTER(AudioPropertyAddress)], C.c_ubyte
        setter = getattr(self.audio, "AudioObjectSetPropertyData", None)
        if setter is not None:
            setter.argtypes = [*args[:4], C.c_uint32, C.c_void_p]
            setter.restype = C.c_int32
        self.cf.CFStringGetLength.argtypes, self.cf.CFStringGetLength.restype = [C.c_void_p], C.c_long
        self.cf.CFStringGetCString.argtypes = [C.c_void_p, C.c_void_p, C.c_long, C.c_uint32]
        self.cf.CFStringGetCString.restype = C.c_bool
        self.cf.CFRelease.argtypes, self.cf.CFRelease.restype = [C.c_void_p], None

    def has_property(self, obj: int, selector: bytes, scope: bytes = b"glob") -> bool:
        prop = ca_property(selector, scope)
        return bool(self.audio.AudioObjectHasProperty(obj, C.byref(prop)))

    def property_size(self, obj: int, selector: bytes, scope: bytes = b"glob") -> int:
        prop, size = ca_property(selector, scope), C.c_uint32()
        if self.audio.AudioObjectGetPropertyDataSize(obj, C.byref(prop), 0, None, C.byref(size)):
            raise OSError(f"CoreAudio {selector!r} size unavailable")
        return size.value

    def _read(self, obj, selector, scope, value, size):
        prop, length = ca_property(selector, scope), C.c_uint32(size)
        if self.audio.AudioObjectGetPropertyData(obj, C.byref(prop), 0, None, C.byref(length), C.byref(value)):
            raise OSError(f"CoreAudio {selector!r} unavailable")
        return length.value

    def read_u32_list(
        self, obj: int, selector: bytes, scope: bytes = b"glob", *, raise_on_error: bool = False,
    ) -> list[int]:
        try:
            size = self.property_size(obj, selector, scope)
            value = (C.c_uint32 * (size // 4))()
            length = self._read(obj, selector, scope, value, C.sizeof(value))
            return list(value)[:length // 4]
        except OSError:
            if raise_on_error:
                raise
            return []

    def read_string(
        self, obj: int, selector: bytes, scope: bytes = b"glob", *, default: str = "",
        raise_on_error: bool = False,
    ) -> str:
        value = C.c_void_p()
        try:
            size = self.property_size(obj, selector, scope)
            if size != C.sizeof(value):
                raise OSError("Invalid CoreAudio string size")
            self._read(obj, selector, scope, value, size)
            if not value:
                return default
            try:
                buffer = C.create_string_buffer(self.cf.CFStringGetLength(value) * 4 + 1)
                if self.cf.CFStringGetCString(value, buffer, len(buffer), 0x08000100):
                    return buffer.value.decode("utf-8", "strict" if raise_on_error else "replace")
                return default
            finally:
                self.cf.CFRelease(value)
        except OSError:
            if raise_on_error:
                raise
            return default

    def set_u32(self, obj: int, selector: bytes, value: int, scope: bytes = b"glob") -> int:
        prop, data = ca_property(selector, scope), C.c_uint32(value)
        return self.audio.AudioObjectSetPropertyData(obj, C.byref(prop), 0, None, C.sizeof(data), C.byref(data))
