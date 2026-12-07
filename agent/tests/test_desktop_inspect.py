import asyncio
import ctypes as C
import io
import json
import struct
import unittest
from contextlib import nullcontext, redirect_stdout, redirect_stderr
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from agent import desktop_inspect as inspect
from agent.cli import main
from agent.coreaudio import AudioPropertyAddress, CoreAudioHAL, ca_property


class InspectCLITests(unittest.TestCase):
    def invoke(self, *args):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(list(args))
        return code, output.getvalue(), error.getvalue()

    def test_arguments(self):
        bad = [[], ["--pid", "0"], ["--pid", "-4"], ["--pid", "1.5"],
               ["--target", " "], ["--pid", "1", "--target", "Codex"]]
        for flag in ("--seconds", "--interval"):
            bad += [["--target", "Codex", flag, value] for value in ("0", "-1", "nan", "inf", "abc")]
        with patch("agent.cli.AgentClient") as client, patch.object(inspect, "desktop_inspect", new_callable=AsyncMock) as run:
            for args in bad:
                with self.subTest(args=args):
                    code, out, err = self.invoke("desktop-inspect", *args, "--json")
                    self.assertEqual((code, err), (2, ""))
                    self.assertEqual(json.loads(out)["error"]["type"], "arguments")
            client.assert_not_called()
            run.assert_not_awaited()

    def test_local_path_defaults_and_json_on_either_side(self):
        async def emit_report(**kwargs):
            kwargs.pop("emit")({"event": "inspection"})
            self.seen = kwargs

        with patch("agent.cli.AgentClient") as client, patch.object(inspect, "desktop_inspect", side_effect=emit_report):
            for prefix, suffix in (([], ["--json"]), (["--json"], []), ([], [])):
                code, output, error = self.invoke(*prefix, "desktop-inspect", "--target", "cOdEx", "--no-capture", *suffix)
                self.assertEqual((code, json.loads(output), error), (0, {"event": "inspection"}, ""))
                self.assertEqual(self.seen, dict(target="cOdEx", pid=None, seconds=10.0, interval=0.25, no_capture=True))
            self.invoke("desktop-inspect", "--pid", "12345", "--seconds", "2.5", "--interval", "0.1")
            self.assertEqual((self.seen["pid"], self.seen["seconds"], self.seen["interval"]), (12345, 2.5, 0.1))
            client.assert_not_called()

    def test_mute_flag_is_forwarded(self):
        with patch.object(inspect, "desktop_inspect", new_callable=AsyncMock) as run:
            code, _, error = self.invoke("desktop-inspect", "--target", "Codex", "--mute", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(run.await_args.kwargs["mute"])


class ProcessTests(unittest.TestCase):
    def test_windows_electron_roots_and_descendants(self):
        processes = [inspect.Process(1, 0, "shell.exe"), inspect.Process(10, 1, "Codex.exe", r"C:\Apps\Codex.exe"),
                     inspect.Process(11, 10, "Codex.exe"), inspect.Process(12, 11, "audio.exe"),
                     inspect.Process(20, 1, "codex.exe"), inspect.Process(30, 1, "other.exe")]
        trees = inspect.process_trees(processes, target="CODEX", pid=None)
        self.assertEqual([t["root_pid"] for t in trees], [10, 20])
        self.assertEqual([p["pid"] for p in trees[0]["processes"]], [10, 11, 12])
        self.assertEqual(inspect.process_trees(processes, target=None, pid=11)[0]["root_pid"], 11)
        self.assertEqual(inspect.process_trees(processes, target=r"c:\apps\codex.exe", pid=None)[0]["root_pid"], 10)

    def test_windows_msix_package_matches_outer_electron_root(self):
        pkg = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1123.12889.0_x64__2p2nqsd0c76g0"
        processes = [
            inspect.Process(9680, 1332, "ChatGPT.exe", pkg + r"\app\ChatGPT.exe"),
            inspect.Process(213300, 9680, "ChatGPT.exe", pkg + r"\app\ChatGPT.exe"),
            inspect.Process(16112, 213300, "codex.exe", pkg + r"\app\resources\codex.exe"),
        ]
        for query in ("Codex", "OpenAI.Codex", "ChatGPT"):
            trees = inspect.process_trees(processes, target=query, pid=None)
            self.assertEqual([t["root_pid"] for t in trees], [9680])
            self.assertEqual([p["pid"] for p in trees[0]["processes"]], [9680, 16112, 213300])

    def test_macos_helpers_bundle_path_and_pid_scope(self):
        path = "/Applications/Codex.app/Contents/"
        processes = [inspect.Process(10, 1, "Codex", path + "MacOS/Codex", "com.openai.codex"),
                     inspect.Process(11, 10, "Codex Helper", path + "Frameworks/Codex Helper.app/Contents/MacOS/Helper", "com.openai.codex"),
                     inspect.Process(12, 11, "audio"), inspect.Process(20, 1, "ChatGPT")]
        for target in ("codex", "COM.OPENAI.CODEX", "/applications/codex.app", "codex.app"):
            trees = inspect.process_trees(processes, target=target, pid=None)
            self.assertEqual([p["pid"] for p in trees[0]["processes"]], [10, 11, 12])
            self.assertEqual(len(trees), 1)
        self.assertEqual(processes[1].app_path, "/Applications/Codex.app")
        # macOS Codex app shipped inside ChatGPT.app with bundle_id com.openai.codex
        bundled = [
            inspect.Process(95364, 1, "ChatGPT", "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT", "com.openai.codex"),
            inspect.Process(95404, 95364, "Codex (Aperitif Renderer)", "/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/Helpers/Codex (Aperitif Renderer).app/Contents/MacOS/Codex (Aperitif Renderer)", "com.openai.codex"),
            inspect.Process(95421, 95404, "codex", "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex", "com.openai.codex"),
        ]
        self.assertEqual([t["root_pid"] for t in inspect.process_trees(bundled, target="Codex", pid=None)], [95364])
        self.assertEqual(inspect.process_trees(processes, target=None, pid=11)[0]["root_pid"], 11)
        self.assertEqual(inspect.process_trees(processes, target="missing", pid=None), [])

    def test_toolhelp_enumeration_and_snapshot_cleanup(self):
        from gateway.endpoints import windows_capture as windows

        index = iter([(10, 1, "Codex.exe"), (11, 10, "Helper.exe")])
        def fill(handle, pointer):
            try:
                pid, ppid, name = next(index)
            except StopIteration:
                return False
            entry = C.cast(pointer, C.POINTER(inspect._ProcessEntry)).contents
            self.assertEqual(entry.size, C.sizeof(inspect._ProcessEntry))
            entry.pid, entry.ppid, entry.exe = pid, ppid, name
            return True
        kernel = NS(CreateToolhelp32Snapshot=Mock(return_value=99), Process32FirstW=Mock(side_effect=fill),
                    Process32NextW=Mock(side_effect=fill))
        images = NS(handle=lambda pid: nullcontext(pid), describe=lambda pid, handle: NS(image_path=f"C:/{pid}.exe"), close=Mock())
        with patch.object(C, "WinDLL", return_value=kernel, create=True), patch.object(C, "get_last_error", return_value=18, create=True), patch.object(windows, "_Processes", return_value=images):
            result = inspect.windows_processes()
        self.assertEqual([(p.pid, p.ppid) for p in result], [(10, 1), (11, 10)])
        self.assertEqual(result[0].image_path, "C:/10.exe")
        kernel.CreateToolhelp32Snapshot.assert_called_once_with(2, 0)
        images.close.assert_called_once_with(99)

    def test_libproc_enumeration(self):
        def listpids(kind, info, buffer, size):
            if buffer is None:
                return 8
            buffer[0], buffer[1] = 10, 11
            return 8
        def pidinfo(pid, flavor, arg, ptr, size):
            self.assertEqual(flavor, 3)
            info = C.cast(ptr, C.POINTER(inspect._BSDInfo)).contents
            info.ppid, info.name = (1 if pid == 10 else 10), b"Codex"
            return size
        def path(pid, buffer, size):
            buffer.value = b"/Applications/Codex.app/Contents/MacOS/Codex"
            return len(buffer.value)
        lib = NS(proc_listpids=Mock(side_effect=listpids), proc_pidinfo=Mock(side_effect=pidinfo), proc_pidpath=Mock(side_effect=path))
        with patch.object(C, "CDLL", return_value=lib), patch.object(inspect.Path, "open", side_effect=OSError):
            processes = inspect.macos_processes()
        self.assertEqual([(p.pid, p.ppid) for p in processes], [(10, 1), (11, 10)])
        self.assertEqual(processes[1].app_path, "/Applications/Codex.app")


class SessionTests(unittest.TestCase):
    def test_shared_hal_abi_scopes_errors_and_setter_status(self):
        audio = Mock()
        cf = Mock()
        with patch.object(C, "CDLL", side_effect=[audio, cf]) as load:
            hal = CoreAudioHAL()
        self.assertEqual(load.call_count, 2)
        self.assertIs(inspect.doctor._AudioProperty, AudioPropertyAddress)
        prop = ca_property(b"stm#", b"inpt")
        self.assertEqual((prop.selector, prop.scope, prop.element),
                         (int.from_bytes(b"stm#", "big"), int.from_bytes(b"inpt", "big"), 0))
        audio.AudioObjectHasProperty.return_value = 1
        self.assertTrue(hal.has_property(2, b"stm#", b"inpt"))

        def size(obj, address, qualifier_size, qualifier, length):
            C.cast(length, C.POINTER(C.c_uint32))[0] = 8
            return 0
        def data(obj, address, qualifier_size, qualifier, length, value):
            C.cast(value, C.POINTER(C.c_uint32))[0] = 42
            C.cast(length, C.POINTER(C.c_uint32))[0] = 4
            return 0
        audio.AudioObjectGetPropertyDataSize.side_effect = size
        audio.AudioObjectGetPropertyData.side_effect = data
        self.assertEqual(hal.read_u32_list(2, b"pdv#", b"inpt"), [42])
        audio.AudioObjectSetPropertyData.side_effect = lambda obj, address, qs, q, length, value: (
            -7 if C.cast(value, C.POINTER(C.c_uint32))[0] == 42 else 0
        )
        self.assertEqual(hal.set_u32(1, b"dIn ", 42), -7)
        self.assertIs(audio.AudioObjectSetPropertyData.restype, C.c_int32)
        audio.AudioObjectGetPropertyData.side_effect = None
        audio.AudioObjectGetPropertyData.return_value = -1
        self.assertEqual(hal.read_u32_list(2, b"pdv#"), [])
        self.assertEqual(hal.read_string(2, b"lnam", default="unknown"), "unknown")
        with self.assertRaisesRegex(OSError, "unavailable"):
            hal.read_u32_list(2, b"pdv#", raise_on_error=True)
        audio.AudioObjectGetPropertyDataSize.side_effect = None
        audio.AudioObjectGetPropertyDataSize.return_value = -1
        with self.assertRaisesRegex(OSError, "size unavailable"):
            hal.read_string(2, b"lnam", raise_on_error=True)
        cf.CFRelease.assert_not_called()

    def test_coreaudio_read_uses_doctor_address_and_releases_strings(self):
        text = C.create_unicode_buffer("unused")
        def size(obj, prop, qualifier_size, qualifier, ptr):
            address = C.cast(prop, C.POINTER(inspect.doctor._AudioProperty)).contents
            selector = address.selector.to_bytes(4, "big")
            C.cast(ptr, C.POINTER(C.c_uint32))[0] = C.sizeof(C.c_void_p) if selector == b"lnam" else 4
            return 0
        def data(obj, prop, qualifier_size, qualifier, length, ptr):
            address = C.cast(prop, C.POINTER(inspect.doctor._AudioProperty)).contents
            if address.selector == int.from_bytes(b"lnam", "big"):
                C.cast(ptr, C.POINTER(C.c_void_p))[0] = C.cast(text, C.c_void_p)
            else:
                C.cast(ptr, C.POINTER(C.c_uint32))[0] = 1
            return 0
        def string(value, buffer, capacity, encoding):
            buffer.value = b"Speakers"
            return True
        audio = NS(AudioObjectGetPropertyDataSize=Mock(side_effect=size), AudioObjectGetPropertyData=Mock(side_effect=data))
        cf = NS(CFStringGetLength=Mock(return_value=8), CFStringGetCString=Mock(side_effect=string), CFRelease=Mock())
        with patch.object(C, "CDLL", side_effect=[audio, cf]):
            binding = inspect._CoreAudio()
        self.assertEqual(binding.read(101, b"piro"), [1])
        self.assertEqual(binding.read(20, b"lnam", string=True), "Speakers")
        cf.CFRelease.assert_called_once()
        cf.CFStringGetCString.return_value = False
        cf.CFStringGetCString.side_effect = None
        self.assertEqual(binding.read(20, b"lnam", string=True), "unknown")
        self.assertEqual(cf.CFRelease.call_count, 2)
        audio.AudioObjectGetPropertyDataSize.side_effect = None
        audio.AudioObjectGetPropertyDataSize.return_value = -1
        with self.assertRaises(OSError):
            binding.read(101, b"piro")

    def test_windows_session_mapping_raw_com_calls(self):
        # ctypes wrappers exercise pointer outputs and the actual session traversal.
        keepalive = []
        def out(ptr, obj):
            keepalive.append(obj)
            C.cast(ptr, C.POINTER(C.POINTER(type(obj))))[0] = C.pointer(obj)
        def scalar(ptr, value):
            C.cast(ptr, C.POINTER(C.c_uint32))[0] = value
        class Control(C.Structure):
            _fields_ = [("pid", C.c_uint32), ("state", C.c_uint32)]
            def GetProcessId(self, ptr): scalar(ptr, self.pid)
            def GetState(self, ptr): scalar(ptr, self.state)
            def QueryInterface(self, interface): return self
        class Sessions(C.Structure):
            _fields_ = [("index", C.c_uint32)]
            def GetCount(self, ptr): scalar(ptr, 4)
            def GetSession(self, index, ptr): out(ptr, Control([10, 11, 12, 999][index], [1, 0, 2, 1][index]))
        class Manager(C.Structure):
            _fields_ = [("index", C.c_uint32)]
            _iid_ = C.c_int(0)
            def GetSessionEnumerator(self, ptr): out(ptr, Sessions())
        class Unknown(C.Structure):
            _fields_ = [("index", C.c_uint32)]
            def QueryInterface(self, interface): return Manager()
        class Device(C.Structure):
            _fields_ = [("index", C.c_uint32)]
            def GetId(self, ptr):
                buffer = C.create_unicode_buffer(f"endpoint-{self.index}")
                keepalive.append(buffer)
                C.cast(ptr, C.POINTER(C.c_void_p))[0] = C.cast(buffer, C.c_void_p)
            def Activate(self, iid, context, params, ptr):
                if self.index == 2:
                    raise OSError("device disappeared")
                out(ptr, Unknown())
        class Devices(C.Structure):
            _fields_ = [("index", C.c_uint32)]
            def GetCount(self, ptr): scalar(ptr, 2)
            def Item(self, index, ptr): out(ptr, Device(index + 1))
        class Enumerator:
            def GetDefaultAudioEndpoint(self, flow, role, ptr): out(ptr, Device(1 if role == 0 else 2))
            def EnumAudioEndpoints(self, flow, state, ptr):
                self.args = flow, state
                out(ptr, Devices())
        # ctypes pointer methods dispatch to contents, as COM pointers do.
        for cls, names in ((Control, ("GetProcessId", "GetState", "QueryInterface")),
                           (Sessions, ("GetCount", "GetSession")), (Device, ("GetId", "Activate")),
                           (Devices, ("GetCount", "Item")), (Unknown, ("QueryInterface",))):
            for name in names:
                setattr(C.POINTER(cls), name, lambda self, *args, name=name: getattr(self.contents, name)(*args))
        types = NS(Device=Device, Devices=Devices, Control=Control, Control2=Control, Sessions=Sessions, Manager=Manager)
        comtypes = NS(IUnknown=Unknown, CLSCTX_INPROC_SERVER=1)
        errors, enumerator = [], Enumerator()
        with patch.object(C, "OleDLL", return_value=NS(CoTaskMemFree=Mock()), create=True):
            result = inspect._read_windows_sessions(enumerator, types, comtypes, {10, 11, 12}, {"endpoint-1": "Speakers"}, errors)
        self.assertEqual(enumerator.args, (0, 1))
        self.assertEqual([s["session_state"] for s in result], ["active", "inactive", "expired"])
        self.assertTrue(all(s["device_name"] == "Speakers" and s["is_default_console"] and not s["is_default_communications"] for s in result))
        self.assertEqual(errors[0]["endpoint_id"], "endpoint-2")

    def test_missing_comtypes_is_reported(self):
        errors = []
        with patch.object(inspect, "import_module", side_effect=ImportError("comtypes missing")):
            self.assertEqual(inspect.windows_audio_sessions({10}, errors), [])
        self.assertIn("comtypes", errors[0]["error"])

    def test_coreaudio_properties_and_partial_unknown(self):
        target = NS(pid=11, instance=101)
        values = {(101, b"piri"): [0], (101, b"piro"): [1], (101, b"pdv#"): [20],
                  (20, b"uid "): "uid-speakers", (20, b"lnam"): "Speakers"}
        audio = NS(read=Mock(side_effect=lambda obj, sel, **kwargs: values[obj, sel]))
        errors = []
        result = inspect.macos_audio_sessions([target, NS(pid=999, instance=9)], {11}, errors, audio)
        self.assertEqual((result[0]["is_running_input"], result[0]["session_state"]), (False, "active"))
        self.assertEqual(result[0]["devices"][0]["endpoint_id"], "uid-speakers")
        audio.read.assert_any_call(101, b"pdv#", scope=b"outp")
        del values[101, b"piro"]
        result = inspect.macos_audio_sessions([target], {11}, errors, audio)
        self.assertEqual(result[0]["session_state"], "unknown")
        self.assertEqual(result[0]["devices"][0]["device_name"], "Speakers")
        with patch.object(inspect, "_CoreAudio", side_effect=OSError("unavailable")):
            result = inspect.macos_audio_sessions([target], {11}, errors)
        self.assertEqual(result[0]["devices"], "unknown")
        self.assertEqual(result[0]["is_running_input"], "unknown")
        self.assertTrue(errors)


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_rms_states_and_window_reset(self):
        for pcm, state in ((None, "no_frames"), (b"\0\0" * 8, "all_zero"), (struct.pack("<h", 16384) * 8, "active_audio")):
            with self.subTest(state=state):
                events = []
                def factory(callback):
                    async def start():
                        if pcm is not None:
                            await callback(pcm)
                    self.endpoint = NS(start=start, stop=AsyncMock(), capture_failed=False, silence_warning=False)
                    return self.endpoint
                clock = NS(now=0.0)
                async def sleep(delay):
                    clock.now += delay
                with patch.object(inspect.time, "monotonic", lambda: clock.now), patch.object(inspect.asyncio, "sleep", sleep):
                    await inspect.capture_levels(factory, seconds=0.025, interval=0.01, emit=events.append)
                self.endpoint.stop.assert_awaited_once()
                summary = events[-1]
                self.assertEqual(summary["audio_state"], state)
                self.assertEqual(summary["frames"], int(pcm is not None))
                self.assertIsNone(summary["dbfs"]) if state != "active_audio" else self.assertAlmostEqual(summary["dbfs"], -6.0206, places=4)
                self.assertEqual(summary["silence_warning"], state == "all_zero")
                self.assertEqual(events[0]["audio_state"], state)
                self.assertEqual(events[1]["audio_state"], "no_frames")
                self.assertEqual(events[1]["cumulative"]["audio_state"], state)
                json.dumps(events, allow_nan=False)

    async def test_start_runtime_failure_and_interrupt_release(self):
        for mode in ("start", "failed", "interrupt", "cancel", "stop"):
            with self.subTest(mode=mode):
                endpoint = NS(start=AsyncMock(), stop=AsyncMock(), capture_failed=mode == "failed", silence_warning=False)
                error = {"start": OSError("start failed"), "interrupt": KeyboardInterrupt(), "cancel": asyncio.CancelledError()}.get(mode)
                if error is not None:
                    endpoint.start.side_effect = error
                if mode == "stop":
                    endpoint.stop.side_effect = OSError("stop failed")
                events = []
                run = inspect.capture_levels(lambda cb: endpoint, seconds=0.02, interval=0.01, emit=events.append)
                if mode in ("interrupt", "cancel"):
                    with self.assertRaises(type(error)):
                        await run
                    self.assertTrue(events[-1]["interrupted"])
                else:
                    await run
                    self.assertEqual(events[-1]["audio_state"], "capture_failed")
                endpoint.stop.assert_awaited_once()

    async def test_exception_during_sampling_releases_endpoint(self):
        endpoint = NS(start=AsyncMock(), stop=AsyncMock(), capture_failed=False, silence_warning=False)
        events = []
        with patch.object(inspect.asyncio, "sleep", side_effect=OSError("poll failed")):
            await inspect.capture_levels(lambda cb: endpoint, seconds=10, interval=0.25, emit=events.append)
        endpoint.stop.assert_awaited_once()
        self.assertEqual(events[-1]["audio_state"], "capture_failed")
        self.assertEqual(events[-1]["error"], "poll failed")

    async def test_macos_inspection_crossmatches_audio_helpers(self):
        from gateway.endpoints.native_desktop import DesktopTarget
        path = "/Applications/Codex.app/Contents/"
        processes = [inspect.Process(10, 1, "Codex", path + "MacOS/Codex"),
                     inspect.Process(11, 10, "Helper", path + "Frameworks/Helper.app/Contents/MacOS/Helper"),
                     inspect.Process(12, 10, "Helper", path + "Frameworks/Helper.app/Contents/MacOS/Helper")]
        targets = [DesktopTarget(11, "Helper", "com.openai.codex", 101), DesktopTarget(12, "Helper", "com.openai.codex", 102)]
        endpoint = NS(start=AsyncMock(), stop=AsyncMock(), capture_failed=False, silence_warning=False)
        def make_endpoint(selected, callback, notes):
            self.assertEqual([t.pid for t in selected], [12, 11])
            return endpoint, [t.pid for t in selected]
        with patch.object(inspect.platform, "system", return_value="Darwin"), patch.object(inspect.doctor, "_desktop_status", return_value={"virtual_devices": []}), patch.object(inspect, "macos_processes", return_value=processes), patch("gateway.endpoints.macos_capture.list_targets", return_value=targets), patch.object(inspect, "macos_audio_sessions", return_value=[{"pid": 12, "session_state": "active"}]), patch.object(inspect, "_macos_endpoint", side_effect=make_endpoint) as constructor:
            events = []
            await inspect.desktop_inspect(target="codex", seconds=0.001, emit=events.append)
            self.assertEqual(events[0]["selected_root_pid"], 10)
            self.assertEqual(events[0]["captured_pids"], [12, 11])
            self.assertEqual(events[0]["process_trees"][0]["processes"][1]["bundle_id"], "com.openai.codex")
            constructor.reset_mock()
            await inspect.desktop_inspect(target="codex", no_capture=True, emit=events.append)
            constructor.assert_not_called()
        endpoint.stop.assert_awaited_once()

    async def test_no_target_tree_reports_capture_failure(self):
        with patch.object(inspect.platform, "system", return_value="Windows"), patch.object(inspect.doctor, "_desktop_status", return_value={"virtual_devices": []}), patch.object(inspect, "windows_processes", return_value=[]), patch.object(inspect, "windows_audio_sessions", return_value=[]):
            events = []
            await inspect.desktop_inspect(pid=999, emit=events.append)
        self.assertEqual(events[0]["candidate_root_pids"], [])
        self.assertEqual(events[0]["captured_pids"], [])
        self.assertEqual(events[-1]["audio_state"], "capture_failed")

    async def test_weighted_rms_peak_and_nonzero(self):
        levels = inspect.Levels()
        levels.add(b"")
        levels.add(b"\0\0" * 6)
        levels.add(struct.pack("<h", 10000) * 2)
        result = levels.snapshot(1)
        self.assertEqual((result["frames"], result["nonzero_frames"], result["peak_rms"], result["rms"]), (2, 1, 10000, 5000))
        sub_lsb = inspect.Levels()
        sub_lsb.add(struct.pack("<h", 1) + b"\0\0" * 319)
        snap = sub_lsb.snapshot(0.02)
        self.assertEqual((snap["frames"], snap["nonzero_frames"], snap["rms"], snap["audio_state"]), (1, 0, 0.0, "all_zero"))

    async def test_windows_inspection_selects_active_root_and_never_playback(self):
        processes = [inspect.Process(10, 1, "Codex.exe"), inspect.Process(11, 10, "helper.exe"), inspect.Process(20, 1, "Codex.exe"), inspect.Process(21, 20, "helper.exe")]
        endpoint = NS(start=AsyncMock(), stop=AsyncMock(), capture_failed=False, silence_warning=False)
        with patch.object(inspect.platform, "system", return_value="Windows"), patch.object(inspect.doctor, "_desktop_status", return_value={"virtual_devices": ["virtual"]}), patch.object(inspect, "windows_processes", return_value=processes), patch.object(inspect, "windows_audio_sessions", return_value=[{"pid": 21, "session_state": "active"}]), patch("gateway.endpoints.windows_capture.WindowsCaptureEndpoint", return_value=endpoint) as constructor:
            events = []
            await inspect.desktop_inspect(target="codex", seconds=0.01, emit=events.append)
            self.assertEqual(events[0]["candidate_root_pids"], [10, 20])
            self.assertEqual(events[0]["selected_root_pid"], 20)
            self.assertEqual(events[0]["captured_pids"], [20])
            self.assertEqual(constructor.call_args.args, (20,))
            self.assertIsNone(constructor.call_args.kwargs["playback"])
            self.assertFalse(constructor.call_args.kwargs["allow_system_loopback"])
            constructor.reset_mock()
            events.clear()
            await inspect.desktop_inspect(target="codex", no_capture=True, emit=events.append)
            constructor.assert_not_called()
            self.assertEqual(len(events), 1)
            endpoint.stop.assert_awaited_once()

    async def test_macos_multi_capture_reuses_endpoint_conversion_and_fails_if_unsupported(self):
        from gateway.endpoints.native_desktop import DesktopTarget
        from gateway.endpoints import macos_capture
        module = NS(record_process=Mock(), record_processes=Mock(), list_audio_processes=Mock())
        targets = [DesktopTarget(11, "helper", instance=101, handle="audio-11"), DesktopTarget(12, "helper", instance=102, handle="audio-12")]
        notes, buffers = [], []
        with patch.object(macos_capture._CatapBackend, "_catap", lambda backend: backend._module or module):
            endpoint, pids = inspect._macos_endpoint(targets, AsyncMock(), notes)
            self.addAsyncCleanup(endpoint.stop)
            await endpoint._open_capture(targets[0])
            self.assertEqual(pids, [11, 12])
            self.assertIsNone(endpoint._playback_device)
            module.record_processes.assert_called_once()
            self.assertEqual(module.record_processes.call_args.args, (["audio-11", "audio-12"],))
            # Exercise the shared converter separately with the same targets.
            endpoint._backend.open_capture(targets[0], lambda samples, rate: buffers.append((samples, rate)), extra_targets=targets[1:])
            cb = module.record_processes.call_args.kwargs["on_buffer"]
            cb(NS(data=struct.pack("<f", 0.5) * 4, format=NS(sample_rate=48000, num_channels=1, sample_type="float", bits_per_sample=32)))
            self.assertEqual(buffers[0][1], 48000)
            self.assertEqual(buffers[0][0].tolist(), [[0.5]] * 4)
            module.record_processes = None
            from gateway.endpoints.native_desktop import CaptureUnavailable
            with self.assertRaisesRegex(CaptureUnavailable, "record_processes"):
                endpoint._backend.open_capture(targets[0], Mock(), extra_targets=targets[1:])

    async def test_mute_rejected_on_windows_before_enumeration(self):
        from agent.client import AgentError
        with patch.object(inspect.platform, "system", return_value="Windows"), patch.object(inspect, "windows_processes") as processes:
            with self.assertRaisesRegex(AgentError, "virtual output device"):
                await inspect.desktop_inspect(target="Codex", mute=True, emit=Mock())
            processes.assert_not_called()

    async def test_macos_mute_reaches_endpoint_and_header(self):
        from gateway.endpoints.native_desktop import DesktopTarget
        from gateway.endpoints import macos_capture
        targets = [DesktopTarget(10, "Codex")]
        processes = [inspect.Process(10, 1, "Codex")]
        endpoint = NS(start=AsyncMock(), stop=AsyncMock(), capture_failed=False, silence_warning=False)
        with patch.object(inspect.platform, "system", return_value="Darwin"), patch.object(inspect.doctor, "_desktop_status", return_value={"virtual_devices": []}), patch.object(inspect, "macos_processes", return_value=processes), patch.object(macos_capture, "list_targets", return_value=targets), patch.object(inspect, "macos_audio_sessions", return_value=[]), patch.object(macos_capture, "MacOSCaptureEndpoint", return_value=endpoint) as constructor:
            events = []
            await inspect.desktop_inspect(target="Codex", mute=True, seconds=0.001, emit=events.append)
        self.assertTrue(events[0]["mute_capture"])
        self.assertTrue(constructor.call_args.kwargs["mute"])
        self.assertEqual(constructor.call_args.kwargs["targets"], targets)
        endpoint.stop.assert_awaited_once()

    async def test_root_selection_prefers_audio_session_and_larger_tree_over_helper(self):
        path = "/Applications/ChatGPT.app/Contents/"
        processes = [
            inspect.Process(10, 1, "Autoupdate", path + "Frameworks/Sparkle.framework/Autoupdate", "com.openai.codex"),
            inspect.Process(20, 1, "ChatGPT", path + "MacOS/ChatGPT", "com.openai.codex"),
            inspect.Process(21, 20, "Helper", path + "Frameworks/Helper.app/Contents/MacOS/Helper", "com.openai.codex"),
        ]
        with patch.object(inspect.platform, "system", return_value="Darwin"), patch.object(inspect.doctor, "_desktop_status", return_value={"virtual_devices": []}), patch.object(inspect, "macos_processes", return_value=processes), patch("gateway.endpoints.macos_capture.list_targets", return_value=[]):
            with patch.object(inspect, "macos_audio_sessions", return_value=[{"pid": 21, "session_state": "inactive"}]):
                events = []
                await inspect.desktop_inspect(target="Codex", no_capture=True, emit=events.append)
                self.assertEqual(events[0]["selected_root_pid"], 20)
            with patch.object(inspect, "macos_audio_sessions", return_value=[]):
                events = []
                await inspect.desktop_inspect(target="Codex", no_capture=True, emit=events.append)
                self.assertEqual(events[0]["selected_root_pid"], 20)

    def test_doubao_alias_matches_doubao_browser_tree(self):
        processes = [
            inspect.Process(50, 1, "豆包浏览器", "/Applications/Doubao.app/Contents/MacOS/Doubao", "com.bot.pc.doubao.browser"),
            inspect.Process(51, 50, "Doubao Browser Helper", "/Applications/Doubao.app/Contents/Frameworks/Helper", "com.bot.pc.doubao.browser.helper"),
        ]
        for query in ("Doubao", "豆包"):
            trees = inspect.process_trees(processes, target=query, pid=None)
            self.assertEqual([t["root_pid"] for t in trees], [50])
            self.assertEqual([p["pid"] for p in trees[0]["processes"]], [50, 51])


if __name__ == "__main__":
    unittest.main()
