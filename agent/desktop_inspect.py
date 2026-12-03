"""Local, read-only process/audio inspection; capture never opens playback."""

from __future__ import annotations

import asyncio
import ctypes as C
import math
import ntpath
import platform
import plistlib
import sys
import time
from dataclasses import asdict, dataclass
from importlib import import_module
from pathlib import Path, PurePosixPath

from . import doctor
from .client import AgentError


def _ensure_gateway_path() -> None:
    root = str(Path(__file__).resolve().parents[1])
    if (Path(root) / "gateway").is_dir() and root not in sys.path:
        sys.path.insert(0, root)


@dataclass
class Process:
    pid: int
    ppid: int
    exe_name: str
    image_path: str = ""
    bundle_id: str | None = None

    @property
    def app_path(self) -> str:
        # The outer bundle owns nested Electron Helper.app bundles.
        path = self.image_path
        end = path.casefold().find(".app/")
        return path[:end + 4] if end >= 0 else ""

    @property
    def package_name(self) -> str:
        # Windows MSIX packages (e.g. WindowsApps/OpenAI.Codex_.../app/ChatGPT.exe).
        normalized = self.image_path.replace("\\", "/")
        marker = "/windowsapps/"
        idx = normalized.casefold().find(marker)
        if idx < 0:
            return ""
        rest = normalized[idx + len(marker):].split("/", 1)[0]
        return rest.split("_", 1)[0]


_TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "doubao": ("doubao", "豆包", "豆包浏览器", "com.bot.pc.doubao.browser", "com.bot.pc.doubao.browser.helper"),
    "豆包": ("doubao", "豆包", "豆包浏览器", "com.bot.pc.doubao.browser", "com.bot.pc.doubao.browser.helper"),
}


def process_trees(processes: list[Process], *, target: str | None, pid: int | None) -> list[dict]:
    by_pid = {p.pid: p for p in processes}
    query = (target or "").strip().casefold().replace("\\", "/").rstrip("/")
    queries = set(_TARGET_ALIASES.get(query, (query,))) if query else set()

    def matches(p):
        path = p.image_path.replace("\\", "/")
        pkg = p.package_name
        bundle = p.bundle_id or ""
        names = (p.exe_name, ntpath.splitext(p.exe_name)[0], path,
                 bundle, bundle.rsplit(".", 1)[-1] if "." in bundle else "",
                 p.app_path, PurePosixPath(p.app_path).name if p.app_path else "",
                 PurePosixPath(p.app_path).stem if p.app_path else "",
                 pkg, pkg.rsplit(".", 1)[-1] if "." in pkg else "")
        return bool(queries & {name.casefold() for name in names if name})

    matched = {p.pid for p in processes if p.pid == pid} if pid is not None else {
        p.pid for p in processes if matches(p)
    }

    def ancestors(p):
        seen = {p.pid}
        parent = p.ppid
        while parent in by_pid and parent not in seen:
            seen.add(parent)
            yield parent
            parent = by_pid[parent].ppid

    roots = sorted(n for n in matched if not any(a in matched for a in ancestors(by_pid[n])))
    return [{"root_pid": root, "processes": [asdict(p) | {"app_path": p.app_path}
             for p in sorted(processes, key=lambda p: p.pid)
             if p.pid == root or root in ancestors(p)]} for root in roots]


class _ProcessEntry(C.Structure):
    _fields_ = [("size", C.c_uint32), ("usage", C.c_uint32), ("pid", C.c_uint32),
                ("heap", C.c_size_t), ("module", C.c_uint32), ("threads", C.c_uint32),
                ("ppid", C.c_uint32), ("priority", C.c_int32), ("flags", C.c_uint32),
                ("exe", C.c_wchar * 260)]


def windows_processes() -> list[Process]:
    _ensure_gateway_path()
    from gateway.endpoints.windows_capture import _Processes, _bind
    from ctypes import wintypes as W

    kernel = C.WinDLL("kernel32", use_last_error=True)
    snapshot = _bind(kernel, "CreateToolhelp32Snapshot", W.HANDLE, W.DWORD, W.DWORD)
    first = _bind(kernel, "Process32FirstW", W.BOOL, W.HANDLE, C.POINTER(_ProcessEntry))
    next_ = _bind(kernel, "Process32NextW", W.BOOL, W.HANDLE, C.POINTER(_ProcessEntry))
    images = _Processes()
    handle = snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    result = []
    try:
        entry = _ProcessEntry()
        entry.size = C.sizeof(entry)
        more = first(handle, C.byref(entry))
        if not more:
            raise C.WinError(C.get_last_error())
        while more:
            if entry.pid:
                path = ""
                try:
                    with images.handle(entry.pid) as process:
                        path = images.describe(entry.pid, process).image_path
                except (OSError, RuntimeError):
                    pass  # Protected or exiting process; retain the tree edge.
                result.append(Process(entry.pid, entry.ppid, entry.exe, path))
            more = next_(handle, C.byref(entry))
        if C.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise C.WinError(C.get_last_error())
    finally:
        images.close(handle)
    return result


class _BSDInfo(C.Structure):
    _fields_ = [(name, C.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid",
        "svuid", "svgid", "reserved",
    )] + [("comm", C.c_char * 16), ("name", C.c_char * 32)] + [
        (name, C.c_uint32) for name in ("nfiles", "pgid", "pjobc", "tdev", "tpgid")
    ] + [("nice", C.c_int32), ("start_sec", C.c_uint64), ("start_usec", C.c_uint64)]


def macos_processes() -> list[Process]:
    lib = C.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_listpids.argtypes = [C.c_uint32, C.c_uint32, C.c_void_p, C.c_int]
    lib.proc_pidinfo.argtypes = [C.c_int, C.c_int, C.c_uint64, C.c_void_p, C.c_int]
    lib.proc_pidpath.argtypes = [C.c_int, C.c_void_p, C.c_uint32]
    for _ in range(4):
        size = lib.proc_listpids(1, 0, None, 0)  # PROC_ALL_PIDS
        if size <= 0:
            raise OSError("libproc process enumeration failed")
        pids = (C.c_int * (size // 4 + 256))()
        used = lib.proc_listpids(1, 0, pids, C.sizeof(pids))
        if used < 0:
            raise OSError("libproc process enumeration failed")
        if used < C.sizeof(pids):
            break
    else:
        raise OSError("libproc process list kept growing")
    result = []
    bundles = {}
    for pid in pids[:used // 4]:
        info, path = _BSDInfo(), C.create_string_buffer(4096)
        if pid <= 0 or lib.proc_pidinfo(pid, 3, 0, C.byref(info), C.sizeof(info)) != C.sizeof(info):
            continue  # PROC_PIDTBSDINFO; process may have exited.
        lib.proc_pidpath(pid, path, len(path))
        image = path.value.decode("utf-8", "replace")
        name = (info.name or info.comm).decode("utf-8", "replace")
        process = Process(pid, info.ppid, PurePosixPath(image).name or name, image)
        if process.app_path:
            if process.app_path not in bundles:
                try:
                    with (Path(process.app_path) / "Contents/Info.plist").open("rb") as stream:
                        bundles[process.app_path] = plistlib.load(stream).get("CFBundleIdentifier")
                except (OSError, ValueError, plistlib.InvalidFileException):
                    bundles[process.app_path] = None
            process.bundle_id = bundles[process.app_path]
        result.append(process)
    return result


def _windows_session_types(comtypes):
    """Only the WASAPI methods used below; retain every preceding vtable slot."""
    from comtypes import GUID, IUnknown, STDMETHOD

    P, H, U = C.POINTER, C.HRESULT, C.c_uint32
    unknown = P(P(IUnknown))

    class Control(IUnknown):
        _iid_ = GUID("{F4B1A599-7266-4319-A8CA-E70ACB11E8CD}")
        _methods_ = [STDMETHOD(H, "GetState", [P(C.c_int)])] + [
            STDMETHOD(H, name, []) for name in (
                "GetDisplayName", "SetDisplayName", "GetIconPath", "SetIconPath", "GetGroupingParam",
                "SetGroupingParam", "RegisterAudioSessionNotification", "UnregisterAudioSessionNotification",
            )]

    class Control2(Control):
        _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
        _methods_ = [STDMETHOD(H, "GetSessionIdentifier", []), STDMETHOD(H, "GetSessionInstanceIdentifier", []),
                     STDMETHOD(H, "GetProcessId", [P(U)])]

    class Sessions(IUnknown):
        _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
        _methods_ = [STDMETHOD(H, "GetCount", [P(C.c_int)]),
                     STDMETHOD(H, "GetSession", [C.c_int, P(P(Control))])]

    class Manager(IUnknown):
        _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
        _methods_ = [STDMETHOD(H, "GetAudioSessionControl", []), STDMETHOD(H, "GetSimpleAudioVolume", []),
                     STDMETHOD(H, "GetSessionEnumerator", [P(P(Sessions))])]

    class Device(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [STDMETHOD(H, "Activate", [P(GUID), U, C.c_void_p, unknown]),
                     STDMETHOD(H, "OpenPropertyStore", []), STDMETHOD(H, "GetId", [P(C.c_void_p)])]

    class Devices(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-C0A0B2D07A44}")
        _methods_ = [STDMETHOD(H, "GetCount", [P(U)]), STDMETHOD(H, "Item", [U, P(P(Device))])]

    class Enumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [STDMETHOD(H, "EnumAudioEndpoints", [C.c_int, U, P(P(Devices))]),
                     STDMETHOD(H, "GetDefaultAudioEndpoint", [C.c_int, C.c_int, P(P(Device))])]

    return SimpleNamespace(Control2=Control2, Control=Control, Sessions=Sessions, Manager=Manager,
                           Device=Device, Devices=Devices, Enumerator=Enumerator)


def _read_windows_sessions(enumerator, types, comtypes, pids, names, errors):
    """Read mappings in one COM apartment; no COM pointers leave this function."""
    free = C.OleDLL("ole32").CoTaskMemFree
    free.argtypes, free.restype = [C.c_void_p], None

    def device_id(device):
        value = C.c_void_p()
        device.GetId(C.byref(value))
        try:
            return C.wstring_at(value)
        finally:
            free(value)

    defaults = {}
    for role, key in ((0, "is_default_console"), (2, "is_default_communications")):
        try:
            device = C.POINTER(types.Device)()
            enumerator.GetDefaultAudioEndpoint(0, role, C.byref(device))
            defaults[key] = device_id(device)
        except Exception as exc:
            errors.append({"stage": key, "error": str(exc)})
    devices, count = C.POINTER(types.Devices)(), C.c_uint32()
    enumerator.EnumAudioEndpoints(0, 1, C.byref(devices))  # eRender, DEVICE_STATE_ACTIVE
    devices.GetCount(C.byref(count))
    result = []
    for index in range(count.value):
        endpoint_id = None
        try:
            device = C.POINTER(types.Device)()
            devices.Item(index, C.byref(device))
            endpoint_id = device_id(device)
            unknown = C.POINTER(comtypes.IUnknown)()
            device.Activate(C.byref(types.Manager._iid_), comtypes.CLSCTX_INPROC_SERVER, None, C.byref(unknown))
            manager = unknown.QueryInterface(types.Manager)
            sessions, length = C.POINTER(types.Sessions)(), C.c_int()
            manager.GetSessionEnumerator(C.byref(sessions))
            sessions.GetCount(C.byref(length))
            for n in range(length.value):
                try:
                    control = C.POINTER(types.Control)()
                    sessions.GetSession(n, C.byref(control))
                    control2 = control.QueryInterface(types.Control2)
                    pid, state = C.c_uint32(), C.c_int()
                    control2.GetProcessId(C.byref(pid))
                    if pid.value not in pids:
                        continue
                    control.GetState(C.byref(state))
                    result.append({"pid": pid.value, "endpoint_id": endpoint_id,
                                   "device_name": names.get(endpoint_id.casefold(), "unknown"),
                                   "session_state": {0: "inactive", 1: "active", 2: "expired"}.get(state.value, "unknown"),
                                   **{key: endpoint_id == value for key, value in defaults.items()},
                                   **{key: "unknown" for key in ("is_default_console", "is_default_communications")
                                      if key not in defaults}})
                except Exception as exc:
                    errors.append({"stage": "audio_session", "endpoint_id": endpoint_id, "error": str(exc)})
        except Exception as exc:
            errors.append({"stage": "render_endpoint", "endpoint_id": endpoint_id, "index": index, "error": str(exc)})
    return result


def windows_audio_sessions(pids: set[int], errors: list) -> list[dict]:
    try:
        comtypes = import_module("comtypes")
        types = _windows_session_types(comtypes)
        # Import initializes the current apartment. Balance our additional init,
        # and release all local interfaces before uninitializing.
        comtypes.CoInitialize()
        try:
            enumerator = comtypes.CoCreateInstance(
                comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), types.Enumerator,
                clsctx=comtypes.CLSCTX_INPROC_SERVER,
            )
            devices = doctor._audio_devices("Windows")
            names = {} if devices == "unknown" else {d.id.casefold(): d.name for d in devices}
            try:
                return _read_windows_sessions(enumerator, types, comtypes, pids, names, errors)
            finally:
                enumerator = None
        finally:
            comtypes.CoUninitialize()
    except Exception as exc:
        errors.append({"stage": "windows_audio_sessions", "error": str(exc)})
        return []


class _CoreAudio:
    """Use doctor's property-address ABI and the same read-only CoreAudio calls."""
    def __init__(self):
        self.audio = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        self.cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        args = [C.c_uint32, C.POINTER(doctor._AudioProperty), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32)]
        self.audio.AudioObjectGetPropertyDataSize.argtypes = args
        self.audio.AudioObjectGetPropertyData.argtypes = [*args, C.c_void_p]
        self.cf.CFStringGetLength.argtypes, self.cf.CFStringGetLength.restype = [C.c_void_p], C.c_long
        self.cf.CFStringGetCString.argtypes = [C.c_void_p, C.c_void_p, C.c_long, C.c_uint32]
        self.cf.CFStringGetCString.restype = C.c_bool
        self.cf.CFRelease.argtypes, self.cf.CFRelease.restype = [C.c_void_p], None

    def read(self, obj, selector, *, scope=b"glob", string=False):
        prop = doctor._AudioProperty(int.from_bytes(selector, "big"), int.from_bytes(scope, "big"), 0)
        size = C.c_uint32()
        if self.audio.AudioObjectGetPropertyDataSize(obj, C.byref(prop), 0, None, C.byref(size)):
            raise OSError(f"CoreAudio {selector!r} size unavailable")
        value = C.c_void_p() if string else (C.c_uint32 * (size.value // 4))()
        if string and size.value != C.sizeof(value):
            raise OSError("Invalid CoreAudio string size")
        if self.audio.AudioObjectGetPropertyData(obj, C.byref(prop), 0, None, C.byref(size), C.byref(value)):
            raise OSError(f"CoreAudio {selector!r} unavailable")
        if not string:
            return list(value)[:size.value // 4]
        if not value:
            return "unknown"
        try:
            buffer = C.create_string_buffer(self.cf.CFStringGetLength(value) * 4 + 1)
            return buffer.value.decode("utf-8") if self.cf.CFStringGetCString(value, buffer, len(buffer), 0x08000100) else "unknown"
        finally:
            self.cf.CFRelease(value)


def macos_audio_sessions(targets, pids: set[int], errors: list, audio=None) -> list[dict]:
    try:
        audio = audio or _CoreAudio()
    except Exception as exc:
        errors.append({"stage": "coreaudio", "error": str(exc)})

    def read(obj, selector, **kwargs):
        try:
            if audio is None or obj is None:
                raise OSError("CoreAudio object unavailable")
            return audio.read(obj, selector, **kwargs)
        except Exception as exc:
            errors.append({"stage": "coreaudio_property", "object_id": obj,
                           "property": selector.decode(), "error": str(exc)})
            return "unknown"

    result = []
    for target in targets:
        if target.pid not in pids:
            continue
        obj = target.instance
        state = {}
        for key, selector in (("is_running_input", b"piri"), ("is_running_output", b"piro")):
            value = read(obj, selector)
            state[key] = bool(value[0]) if value != "unknown" and value else "unknown"
        ids = read(obj, b"pdv#", scope=b"outp")
        devices = "unknown" if ids == "unknown" else [
            {"audio_object_id": device, "endpoint_id": read(device, b"uid ", string=True),
             "device_name": read(device, b"lnam", string=True)} for device in ids
        ]
        in_ids = read(obj, b"pdv#", scope=b"inpt")
        input_devices = "unknown" if in_ids == "unknown" else [
            {"audio_object_id": device, "endpoint_id": read(device, b"uid ", string=True),
             "device_name": read(device, b"lnam", string=True)} for device in in_ids
        ]
        result.append({"pid": target.pid, "audio_object_id": obj, **state, "devices": devices,
                       "input_devices": input_devices,
                       "session_state": "active" if state["is_running_output"] is True else
                       "inactive" if state["is_running_output"] is False else "unknown"})
    return result


class Levels:
    """PCM callback frames (20 ms endpoint blocks), RMS in signed PCM16 units."""
    def __init__(self):
        self.frames = self.nonzero_frames = self.samples = self.energy = self.peak = 0

    def add(self, pcm: bytes):
        _ensure_gateway_path()
        from gateway.audio_dsp import pcm16_rms

        if not pcm:
            return
        rms = pcm16_rms(pcm)
        count = len(pcm) // 2
        self.frames += 1
        self.nonzero_frames += int(rms > 0)
        self.samples += count
        self.energy += rms * rms * count
        self.peak = max(self.peak, rms)

    def snapshot(self, elapsed, failed=False, warning=False):
        rms = math.sqrt(self.energy / self.samples) if self.samples else 0.0
        return {"elapsed_s": round(elapsed, 3), "frames": self.frames, "nonzero_frames": self.nonzero_frames,
                "rms": rms, "peak_rms": self.peak, "dbfs": 20 * math.log10(rms / 32768) if rms else None,
                "capture_failed": failed, "silence_warning": warning or (self.frames > 0 and not self.nonzero_frames),
                "audio_state": "capture_failed" if failed else "no_frames" if not self.frames else
                "active_audio" if self.nonzero_frames else "all_zero"}


async def capture_levels(factory, *, seconds: float, interval: float, emit):
    cumulative, window = Levels(), Levels()

    async def on_pcm(pcm):
        cumulative.add(pcm)
        window.add(pcm)

    endpoint = None
    started = time.monotonic()
    failed, error, interrupted = False, None, False
    try:
        endpoint = factory(on_pcm)
        await endpoint.start()
        started = time.monotonic()
        while True:
            remaining = seconds - (time.monotonic() - started)
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))
            failed = bool(endpoint.capture_failed)
            elapsed = time.monotonic() - started
            emit({"event": "levels", **window.snapshot(elapsed, failed, endpoint.silence_warning),
                  "cumulative": cumulative.snapshot(elapsed, failed, endpoint.silence_warning)})
            window = Levels()
            if failed:
                break
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
        raise
    except Exception as exc:
        failed, error = True, str(exc) or type(exc).__name__
    finally:
        try:
            if endpoint is not None:
                await endpoint.stop()
        except Exception as exc:
            failed, error = True, str(exc) or type(exc).__name__
        finally:
            emit({"event": "summary", **cumulative.snapshot(time.monotonic() - started, failed,
                  bool(endpoint and endpoint.silence_warning)), "error": error, "interrupted": interrupted})


def _macos_endpoint(targets, on_pcm, notes, *, mute=False):
    _ensure_gateway_path()
    from gateway.endpoints.macos_capture import MacOSCaptureEndpoint

    return MacOSCaptureEndpoint(
        targets[0], on_pcm=on_pcm, playback=None, targets=targets, mute=mute,
    ), [t.pid for t in targets]


async def desktop_inspect(*, target=None, pid=None, seconds=10.0, interval=0.25, no_capture=False, mute=False, emit):
    system = platform.system()
    if system not in ("Windows", "Darwin"):
        raise AgentError("desktop_inspect", "desktop-inspect requires Windows or macOS")
    if system == "Windows" and mute:
        raise AgentError("desktop_inspect", "Windows capture cannot mute via the system mixer to prevent speaker output; route the app output to a separate virtual output device.")
    errors, notes, audio_targets = [], [], []
    desktop = doctor._desktop_status(doctor._os_status(), ())
    try:
        processes = windows_processes() if system == "Windows" else macos_processes()
    except Exception as exc:
        raise AgentError("desktop_inspect", f"Process enumeration failed: {exc}") from exc
    if system == "Darwin":
        try:
            _ensure_gateway_path()
            from gateway.endpoints.macos_capture import list_targets

            audio_targets = list_targets()
            by_pid = {p.pid: p for p in processes}
            for audio_target in audio_targets:
                if audio_target.pid in by_pid and audio_target.bundle_id:
                    by_pid[audio_target.pid].bundle_id = audio_target.bundle_id
        except Exception as exc:
            errors.append({"stage": "catap_audio_processes", "error": str(exc)})
    trees = process_trees(processes, target=target, pid=pid)
    pids = {p["pid"] for tree in trees for p in tree["processes"]}
    sessions = windows_audio_sessions(pids, errors) if system == "Windows" else macos_audio_sessions(audio_targets, pids, errors)
    active = {s["pid"] for s in sessions if s["session_state"] == "active"}
    with_audio = {s["pid"] for s in sessions}
    selected = max(
        trees,
        key=lambda tree: (
            bool(active & {p["pid"] for p in tree["processes"]}),
            bool(with_audio & {p["pid"] for p in tree["processes"]}),
            len(tree["processes"]),
            -tree["root_pid"],
        ),
    ) if trees else None
    candidates = [tree["root_pid"] for tree in trees]
    if len(trees) > 1:
        notes.append("Multiple independent roots; prefer active audio. Use --pid to select a root precisely.")
    if not trees:
        notes.append("No matching process tree.")
    header = {"event": "inspection", "platform": system, "target": target, "pid": pid,
              "virtual_devices": desktop["virtual_devices"], "process_trees": trees,
              "audio_sessions": sessions, "candidate_root_pids": candidates,
              "selected_root_pid": selected["root_pid"] if selected else None, "captured_pids": [],
              "capture_enabled": not no_capture, "mute_capture": mute, "rms_unit": "pcm16", "frame_unit": "PCM callback block",
              "dbfs_silence": None, "errors": errors, "notes": notes}
    if no_capture:
        emit(header)
        return

    def factory(on_pcm):
        if selected is None:
            raise RuntimeError("No matching process tree to capture")
        if system == "Windows":
            _ensure_gateway_path()
            from gateway.endpoints.windows_capture import WindowsCaptureEndpoint

            header["captured_pids"] = [selected["root_pid"]]
            header["capture_scope"] = "root_and_descendants"
            return WindowsCaptureEndpoint(selected["root_pid"], on_pcm=on_pcm, playback=None, allow_system_loopback=False)
        selected_pids = {p["pid"] for p in selected["processes"]}
        targets = sorted((t for t in audio_targets if t.pid in selected_pids), key=lambda t: (t.pid not in active, t.pid))
        if not targets:
            raise RuntimeError("No catap audio process in the selected tree")
        endpoint, header["captured_pids"] = _macos_endpoint(targets, on_pcm, notes, **({"mute": True} if mute else {}))
        return endpoint

    # Prepare the endpoint before emitting the header so capture scope is explicit.
    def prepare(on_pcm):
        try:
            return factory(on_pcm)
        finally:
            emit(header)

    await capture_levels(prepare, seconds=seconds, interval=interval, emit=emit)
