"""Standard-library tests for the adapter and the real simulator."""
import csv
from contextlib import contextmanager
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine_tools import EngineTools, wav_metrics
from drive_sessions import DriveSessions
from recover_drive import recover


BINARY = os.getenv("FIRING_ORDER_BINARY")


class AdapterValidation(unittest.TestCase):
    def test_bad_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "executable"):
                EngineTools(Path(folder) / "missing", Path(folder) / "renders")
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "FIRING_ORDER_BINARY"):
            EngineTools.from_env()

    def test_process_errors(self):
        tools = EngineTools(Path(sys.executable), Path("."))
        with patch("engine_tools.subprocess.Popen", side_effect=OSError("permission denied")):
            with self.assertRaisesRegex(RuntimeError, "Could not start Firing Order --control"):
                tools._run(["--control"], script="quit\n")
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            tools._run(["-c", "import time; time.sleep(10)"], timeout=0.1)
        with self.assertRaisesRegex(RuntimeError, "code 4.*device unavailable"):
            tools._run(["-c", "import sys; sys.stderr.write('device unavailable'); sys.exit(4)"])

    def test_playback_uses_bounded_native_call(self):
        tools = EngineTools(Path(sys.executable), Path("."), speakers_enabled=True)
        engine = {"id": 1, "name": "Muscle V8"}
        done = subprocess.CompletedProcess([], 0, "Playback complete.\n", "")
        with patch.object(tools, "list_engines", return_value=[engine]), patch.object(tools, "_require_machine"):
            with patch.object(tools, "_run", return_value=done) as run:
                reply = tools.play(1, 0.5, "cabin", 0.2)
                run.assert_called_once_with(["--play", "1", "0.5", "2", "0.2"], timeout=9)
        self.assertTrue(reply["completed"])


class ExpiryScheduling(unittest.TestCase):
    def test_early_and_stale_callbacks_preserve_current_deadline(self):
        now = 10.0
        timers = []

        def timer(delay, callback, args):
            scheduled = Mock()
            scheduled.delay = delay
            scheduled.fire = lambda: callback(*args)
            timers.append(scheduled)
            return scheduled

        sessions = DriveSessions(idle_seconds=2)
        session = sessions.active = Mock()
        sessions.deadline = 12.75
        with patch("drive_sessions.time.monotonic", side_effect=lambda: now), \
                patch("drive_sessions.Timer", side_effect=timer):
            sessions._arm(session)
            initial = timers[-1]
            self.assertEqual(initial.delay, 2)
            now = 11.0
            initial.fire()
            early_retry = timers[-1]
            self.assertIsNot(early_retry, initial)
            self.assertEqual(early_retry.delay, 1)
            self.assertEqual(sessions.expires_at, 12)
            session.close.assert_not_called()

            now = 11.25
            sessions._arm(session)
            renewed = timers[-1]
            self.assertEqual(sessions.expires_at, 12.75)
            early_retry.cancel.assert_called_once()
            now = 12.5
            initial.fire()
            early_retry.fire()
            self.assertIs(timers[-1], renewed)
            session.close.assert_not_called()

            renewed.fire()
            last = timers[-1]
            self.assertIsNot(last, renewed)
            self.assertEqual(last.delay, 0.25)
            now = 12.75
            last.fire()
            renewed.fire()
            session.close.assert_called_once()
            self.assertIsNone(sessions.active)
            self.assertIsNone(sessions.timer)


@unittest.skipUnless(BINARY, "Set FIRING_ORDER_BINARY to a built executable.")
class NativeIntegration(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcp test ")
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name).resolve() / "renders"
        self.tools = EngineTools(Path(BINARY), self.output)

    def test_inventory_help_and_single_render(self):
        status = self.tools.status()
        engines = self.tools.list_engines()
        rows = self.tools._run(["--list"]).stdout.splitlines()
        self.assertEqual(status["engine_count"], len(rows))
        self.assertEqual(len(engines), len(rows))
        for index, (row, engine) in enumerate(zip(rows, engines), start=1):
            self.assertEqual(engine["id"], index)
            self.assertEqual(row.strip(), f'{index}  {engine["name"]:<22} {engine["description"]}')
        self.assertIn("Muscle V8", {engine["name"] for engine in engines})
        self.assertTrue(status["machine_controls"])
        self.assertFalse(status["speakers_enabled"])
        help_info = self.tools.cli_help()
        self.assertIn("--render-all", help_info["usage"])
        self.assertIn("--trace", help_info["trace_usage"])
        render = self.tools.render(1, 1, "cabin")
        self.assertTrue(Path(render["wav_path"]).is_file())
        self.assertFalse(render["audio"]["silent"])
        self.assertEqual(render["audio"]["sample_rate_hz"], 48000)
        self.assertAlmostEqual(render["audio"]["duration_seconds"], 1, places=2)
        with Path(render["telemetry_path"]).open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), render["telemetry_rows"])
        self.assertEqual(float(rows[0]["time_s"]), 0)
        self.assertEqual(self.tools.analyze(render["render_id"])["rms_dbfs"], render["audio"]["rms_dbfs"])
        second = self.tools.render(1, 0.5, "engine_bay", False)
        self.assertNotEqual(render["render_id"], second["render_id"])
        self.assertIsNone(second["telemetry_path"])

    def test_batch_and_all_engine_self_test(self):
        batch = self.tools.render_all(0.5)
        self.assertEqual(batch["microphone"], "outside")
        inventory = self.tools.list_engines()
        self.assertEqual([render["engine"] for render in batch["renders"]], inventory)
        self.assertTrue(all(Path(render["wav_path"]).is_file() for render in batch["renders"]))
        self.assertEqual(len({render["wav_path"] for render in batch["renders"]}), len(inventory))
        self.assertEqual(len(list(self.output.iterdir())), 1)
        report = self.tools.self_test()
        self.assertTrue(report["passed"], report)
        self.assertEqual([item["engine"] for item in report["engines"]], inventory)
        self.assertTrue(all(item["passed"] for item in report["engines"]))

    def test_scripted_controls_and_recording(self):
        radial_id = next(engine["id"] for engine in self.tools.list_engines() if engine["name"] == "Radial Aircraft")
        result = self.tools.drive(1, [
            {"seconds": 1.5, "record": True, "volume": 0.5, "microphone": "engine_bay"},
            {"seconds": 0.5, "shift": "up", "brake": 0.85, "clutch": 1, "traction": False},
            {"seconds": 0.9, "throttle": 1, "clutch": 0},
            {"seconds": 1.2, "brake": 0, "record": False},
            {"seconds": 0.5, "shift": "down", "throttle": 0.25, "automatic": True},
            {"seconds": 0.1, "toggle_ignition": True, "blip": True},
            {"seconds": 0.3, "toggle_ignition": True, "auto_drive": True, "engine_id": radial_id},
            {"seconds": 0.1, "shift": "up", "microphone": "cabin", "volume": 0, "record": True},
        ])
        idle, first, launch, release, down, off, aircraft, last = result["telemetry"]
        self.assertTrue(idle["running"])
        self.assertEqual(idle["microphone"], 1)
        self.assertAlmostEqual(idle["volume"], 0.5)
        self.assertEqual(first["shift"], "ok")
        self.assertEqual(first["gear"], 1)
        self.assertGreater(first["clutch_pedal"], 0.9)
        self.assertFalse(first["traction_enabled"])
        self.assertTrue(launch["launch"])
        self.assertFalse(release["launch"])
        self.assertFalse(release["recording"])
        self.assertGreater(release["speed_kmh"], 1)
        self.assertIn(down["shift"], ("ok", "too_fast", "at_end"))
        self.assertTrue(down["automatic"])
        self.assertFalse(off["running"])
        self.assertGreater(off["gas_pedal"], 0.25)
        self.assertTrue(aircraft["auto_drive"])
        self.assertTrue(aircraft["propeller"])
        self.assertFalse(aircraft["shift_recommended"])
        self.assertEqual(aircraft["engine_id"], radial_id)
        self.assertEqual(last["shift"], "at_end")
        self.assertEqual(last["microphone"], 2)
        self.assertEqual(last["volume"], 0)
        self.assertAlmostEqual(last["time_seconds"], result["seconds"])
        self.assertAlmostEqual(result["audio"]["duration_seconds"], 3)
        self.assertFalse(result["audio"]["silent"])
        self.assertEqual(self.tools.analyze(result["render_id"])["wav_path"], result["wav_path"])

    def test_unrecorded_drive_and_rejections(self):
        result = self.tools.drive(1, [{"seconds": 0.01}])
        self.assertEqual(result["telemetry"][0]["frames"], 480)
        self.assertIsNone(result["wav_path"])
        for steps in (
            [], [{"seconds": 61}], [{"seconds": 31}, {"seconds": 30}],
            [{"seconds": 0.5, "engine_id": 999}], [{"seconds": 0.5, "record": 1}],
            [{"seconds": 0.5, "throttle": float("nan")}],
            [{"seconds": 0.5, "command": "quit"}], [{"seconds": 0.5, "brake": -0.2}],
        ):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                self.tools.drive(1, steps)
        for seconds in (True, 0.49, float("inf")):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.tools.render(1, seconds)
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.tools.play(1)
        with self.assertRaisesRegex(ValueError, "Invalid render ID"):
            self.tools.analyze("../file")
        with self.assertRaisesRegex(ValueError, "No generated WAV"):
            self.tools.analyze("0" * 32)
        self.assertFalse(self.output.exists())

    def test_native_input_validation_and_no_overwrite(self):
        for args, script in (
            (["--control"], "pedals 1 0 5\n"),
            (["--control"], "advance 2880001\n"),
            (["--control"], "advance 200 junk\n"),
            (["--control"], "x" * 256 + "\n"),
            (["--play", "1", "0.1", "0", "0.25"], None),
        ):
            with self.subTest(args=args, script=script):
                result = self.tools._run(args, script=script, allowed=(1,))
                self.assertNotEqual(result.stderr, "")
        self.output.mkdir()
        wav = self.output / "drive.wav"
        wav.write_bytes(b"keep")
        with self.assertRaisesRegex(RuntimeError, "Cannot create drive.wav"):
            self.tools._run(["--control"], script="record 1\nadvance 480\n", cwd=self.output)
        self.assertEqual(wav.read_bytes(), b"keep")

    def test_failed_drive_removes_staging(self):
        native_run = self.tools._run

        def fail_after_write(args, **kwargs):
            if args == ["--control"]:
                (kwargs["cwd"] / "drive.wav").write_bytes(b"partial")
                raise RuntimeError("simulator stopped")
            return native_run(args, **kwargs)

        with patch.object(self.tools, "_run", side_effect=fail_after_write):
            with self.assertRaisesRegex(RuntimeError, "simulator stopped"):
                self.tools.drive(1, [{"seconds": 0.5, "record": True}])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_session_expiry_and_shutdown_reap_process(self):
        sessions = DriveSessions(idle_seconds=0.04)
        self.addCleanup(sessions.shutdown)
        for attempt in range(12):
            with self.subTest(attempt=attempt):
                with patch.object(sessions, "_arm", wraps=sessions._arm) as arm:
                    drive_id = sessions.start(self.tools, 1)["drive_id"]
                session = arm.call_args.args[0]
                process, staging = session.process, session.cwd
                deadline = time.monotonic() + 5
                while (process.poll() is None or staging.exists()) and time.monotonic() < deadline:
                    time.sleep(0.01)
                # Check the timer itself performed cleanup before calling another tool.
                self.assertIsNotNone(process.poll())
                self.assertFalse(staging.exists())
                with self.assertRaisesRegex(ValueError, "expired"):
                    sessions.operate(drive_id, "telemetry")
        self.assertEqual(list(self.output.iterdir()), [])

        sessions = DriveSessions()
        self.addCleanup(sessions.shutdown)
        drive_id = sessions.start(self.tools, 1)["drive_id"]
        process = sessions.active.process
        sessions.operate(drive_id, "record", True)
        sessions.operate(drive_id, "advance", 0.01)
        sessions.shutdown()
        self.assertIsNotNone(process.poll())
        self.assertEqual(list(self.output.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_render_retries_exclusive_lock(self):
        import _winapi
        from threading import Timer
        run = self.tools._run

        def lock_wav(args, **kwargs):
            result = run(args, **kwargs)
            if args[0] == "--render":
                path = kwargs["cwd"] / "engine.wav"
                handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0,
                                            _winapi.OPEN_EXISTING, 0, 0)
                timer = Timer(0.25, _winapi.CloseHandle, args=(handle,))
                timer.start()
                self.addCleanup(timer.join)
            return result

        with patch.object(self.tools, "_run", lock_wav):
            result = self.tools.render(1, 0.5, telemetry=False)
        self.assertFalse(result["audio"]["silent"])
        self.assertEqual(list(self.output.iterdir()), [Path(result["wav_path"]).parent])

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_crashed_drive_with_locked_diagnostics(self):
        import _winapi
        sessions, key, wav = self.recorded_drive()
        session = sessions.active
        session.process.kill()
        session.process.wait(timeout=5)
        handle = _winapi.CreateFile(str(session.errors), _winapi.GENERIC_READ, 0, 0,
                                    _winapi.OPEN_EXISTING, 0, 0)
        try:
            with self.assertRaisesRegex(RuntimeError, "diagnostics unavailable") as error:
                sessions.stop(key)
            self.assertIn(str(wav), str(error.exception))
            self.assertTrue(wav.exists())
            fresh = sessions.start(self.tools, 1)
            sessions.stop(fresh["drive_id"])
        finally:
            _winapi.CloseHandle(handle)

    def test_persistent_publication_failure_retains_audio_and_csv(self):
        with patch.object(Path, "rename", side_effect=PermissionError("locked")) as rename:
            with self.assertLogs("engine_tools", level="ERROR") as logs:
                with self.assertRaisesRegex(RuntimeError, "Files retained") as error:
                    self.tools.render(1, 0.5)
        self.assertEqual(rename.call_count, 5)
        retained, = self.output.glob(".render-*/output")
        self.assertIn(str(retained), str(error.exception))
        self.assertIn(str(retained), logs.output[0])
        self.assertTrue((retained / "telemetry.csv").is_file())
        self.assertFalse(wav_metrics(retained / "engine.wav")["silent"])

    def test_nonzero_exit_at_close_preserves_recording(self):
        sessions, key, wav = self.recorded_drive()
        process = sessions.active.process
        wait = process.wait

        def failed_exit(timeout):
            wait(timeout=timeout)
            return 7

        with patch.object(process, "wait", failed_exit):
            with self.assertLogs("drive_sessions", level="ERROR") as logs:
                with self.assertRaisesRegex(RuntimeError, "code 7") as error:
                    sessions.stop(key)
        self.assertIn(str(wav), str(error.exception))
        self.assertIn(str(wav), logs.output[0])
        self.assertEqual(wav_metrics(wav)["duration_seconds"], 0.2)
        self.assertIsNone(sessions.active)

    def test_crash_before_expiry_and_shutdown(self):
        for action in ("expiry", "shutdown"):
            with self.subTest(action=action):
                sessions, key, wav = self.recorded_drive()
                session = sessions.active
                session.process.kill()
                session.process.wait(timeout=5)
                original = wav.read_bytes()
                self.assertGreater(len(original), 44)
                self.assertEqual(original[40:44], bytes(4))
                if action == "expiry":
                    with sessions.lock:
                        sessions.idle_seconds = 0.04
                        sessions._arm(session)
                    # An early wake can replace the timer. Wait for cleanup itself.
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with sessions.lock:
                            if sessions.active is None:
                                break
                        time.sleep(0.01)
                else:
                    sessions.shutdown()
                self.assertIsNone(sessions.active)
                recovered = wav.with_name("partial.wav")
                frames = recover(wav, recovered)
                self.assertEqual(frames, (len(original) - 44) // 4)
                self.assertEqual(recovered.read_bytes()[44:], original[44:44 + frames * 4])
                self.assertAlmostEqual(wav_metrics(recovered)["duration_seconds"], frames / 48000, places=6)
                with self.assertRaises(FileExistsError):
                    recover(wav, wav)
                with self.assertRaises(FileExistsError):
                    recover(wav, recovered)
                with self.assertRaises(ValueError):
                    recover(recovered, wav.with_name("unexpected.wav"))
                self.assertEqual(wav.read_bytes(), original)

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_analyze_short_and_persistent_locks(self):
        import _winapi
        from threading import Timer
        result = self.tools.render(1, 0.5)
        path = result["wav_path"]
        for transient in (True, False):
            handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
            if transient:
                timer = Timer(0.25, _winapi.CloseHandle, args=(handle,))
                timer.start()
                self.addCleanup(timer.join)
                analysis = self.tools.analyze(result["render_id"])
                self.assertEqual(analysis["rms_dbfs"], result["audio"]["rms_dbfs"])
            else:
                try:
                    with self.assertRaisesRegex(RuntimeError, "retry analyze_render"):
                        self.tools.analyze(result["render_id"])
                finally:
                    _winapi.CloseHandle(handle)
        self.assertEqual(self.tools.analyze(result["render_id"]), analysis)

    def recorded_drive(self):
        sessions = DriveSessions()
        self.addCleanup(sessions.shutdown)
        drive_id = sessions.start(self.tools, 1)["drive_id"]
        sessions.operate(drive_id, "record", True)
        sessions.operate(drive_id, "advance", 0.2)
        return sessions, drive_id, sessions.active.cwd / "drive.wav"

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_windows_reader_denies_rename_during_stop(self):
        sessions, drive_id, wav = self.recorded_drive()
        with wav.open("rb") as reader:
            with self.assertLogs("drive_sessions", level="WARNING"):
                result = sessions.stop(drive_id)
            self.assertEqual(reader.read(), Path(result["wav_path"]).read_bytes())
        self.assertEqual(self.tools.analyze(result["render_id"])["duration_seconds"], 0.2)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_exclusive_windows_lock_preserves_original(self):
        import _winapi
        sessions, drive_id, wav = self.recorded_drive()
        publish = self.tools._output

        @contextmanager
        def locked_output(**kwargs):
            # Acquire an exclusive handle once the simulator has closed its writer.
            handle = _winapi.CreateFile(str(wav), _winapi.GENERIC_READ, 0, 0,
                                       _winapi.OPEN_EXISTING, 0, 0)
            try:
                with publish(**kwargs) as paths:
                    yield paths
            finally:
                _winapi.CloseHandle(handle)

        with patch.object(self.tools, "_output", locked_output):
            with self.assertRaisesRegex(RuntimeError, "Original retained") as error:
                sessions.stop(drive_id)
        self.assertIn(str(wav), str(error.exception))
        self.assertIsNone(sessions.active)
        sessions.shutdown()
        self.assertEqual(list(self.output.iterdir()), [wav.parent])
        self.assertEqual(wav_metrics(wav)["duration_seconds"], 0.2)

    def test_failed_publication_keeps_recoverable_recording(self):
        sessions, drive_id, wav = self.recorded_drive()
        with patch.object(Path, "rename", side_effect=PermissionError("publication blocked")):
            with self.assertRaisesRegex(RuntimeError, "Original retained"):
                sessions.stop(drive_id)
        sessions.shutdown()
        self.assertEqual(list(self.output.iterdir()), [wav.parent])
        self.assertEqual(wav_metrics(wav)["duration_seconds"], 0.2)

    def test_stop_returns_recording_when_staging_cleanup_fails(self):
        sessions = DriveSessions()
        self.addCleanup(sessions.shutdown)
        drive_id = sessions.start(self.tools, 1)["drive_id"]
        session = sessions.active
        self.addCleanup(session.cleanup)
        with patch("drive_sessions.MAX_OPERATIONS", 2):
            sessions.operate(drive_id, "record", True)
            sessions.operate(drive_id, "advance", 0.1)
            with self.assertRaisesRegex(ValueError, "operation limit"):
                sessions.operate(drive_id, "traction", False)
        import shutil
        remove_tree = shutil.rmtree

        def locked_staging(path, *args, **kwargs):
            if Path(path) == session.cwd:
                raise PermissionError("staging locked")
            return remove_tree(path, *args, **kwargs)

        with patch.object(shutil, "rmtree", locked_staging):
            with self.assertLogs("drive_sessions", level="WARNING") as logs:
                result = sessions.stop(drive_id)
        self.assertIn("staging locked", logs.output[0])
        self.assertIsNotNone(session.process.poll())
        self.assertIsNone(sessions.active)
        self.assertTrue(Path(result["wav_path"]).is_file())
        self.assertEqual(self.tools.analyze(result["render_id"])["duration_seconds"], 0.1)

    def test_publish_returns_wav_when_empty_staging_directory_cannot_be_removed(self):
        with patch("engine_tools.shutil.rmtree", side_effect=PermissionError("output staging locked")):
            with self.assertLogs("engine_tools", level="WARNING") as logs:
                result = self.tools.render(1, 0.5, telemetry=False)
        self.assertIn("output staging locked", logs.output[0])
        self.assertEqual(self.tools.analyze(result["render_id"])["wav_path"], result["wav_path"])
