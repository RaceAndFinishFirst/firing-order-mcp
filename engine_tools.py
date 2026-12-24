"""Bounded, local adapter for the Firing Order CLI and control protocol."""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from array import array
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Literal

logger = logging.getLogger(__name__)

MICROPHONES = {"outside": 0, "engine_bay": 1, "cabin": 2}
Microphone = Literal["outside", "engine_bay", "cabin"]
MAX_SECONDS = 60
MAX_BATCH_SECONDS = 10
MAX_PLAY_SECONDS = 15
MAX_STEPS = 100
RATE = 48000
MACHINE_VERSION = "3"
CANCEL_POLL_SECONDS = 0.1
PEDALS = ("throttle", "brake", "clutch")
SWITCHES = ("automatic", "traction", "auto_drive", "record")
BUTTONS = ("blip", "toggle_ignition")
STEP_FIELDS = {*PEDALS, *SWITCHES, *BUTTONS, "seconds", "engine_id", "shift", "volume", "microphone"}
LIST_LINE = re.compile(r"^\s*(\d+)\s{2,}(.+?)\s{2,}(.+)$")
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
TRACE_LINE = re.compile(
    rf"^\s*({NUMBER}) rpm\s+({NUMBER}) gear\s+(-?\d+) v\s+({NUMBER}) "
    rf"thr\s+({NUMBER}) map\s+({NUMBER}) boost\s+({NUMBER}) kW\s+({NUMBER})\s*$"
)
PEAK_LINE = re.compile(r"\(peak (\d+) rpm, (-?\d+) kW\)\s*$")
TRACE_COLUMNS = ["time_s", "rpm", "gear", "speed_kmh", "throttle", "map_ratio", "boost", "power_kw"]


def wav_metrics(path: Path) -> dict:
    """Inspect generated stereo PCM without loading an entire file into memory."""
    with wave.open(str(path), "rb") as wav:
        channels, width, rate, frames = (
            wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()
        )
        if channels != 2 or width != 2 or rate != RATE or wav.getcomptype() != "NONE":
            raise ValueError("Expected upstream Firing Order 48 kHz stereo 16-bit PCM.")
        if not 0 < frames <= MAX_SECONDS * rate + 256:
            raise ValueError("Unexpected WAV duration.")
        peak = 0
        squares = 0
        count = clipped = 0
        while data := wav.readframes(8192):
            values = array("h", data)
            if sys.byteorder != "little":
                values.byteswap()
            peak = max(peak, max(abs(value) for value in values))
            squares += sum(value * value for value in values)
            count += len(values)
            clipped += sum(abs(value) >= 32767 for value in values)
        if count != frames * channels:
            raise ValueError("Truncated WAV audio.")
    def dbfs(value: float) -> float | None:
        return round(20 * math.log10(value / 32768), 2) if value else None
    return {
        "sample_rate_hz": rate, "channels": channels, "bits_per_sample": width * 8,
        "duration_seconds": round(frames / rate, 6),
        "peak_dbfs": dbfs(peak), "rms_dbfs": dbfs(math.sqrt(squares / count)),
        "full_scale_samples": clipped, "silent": peak == 0,
    }


def retry_locked(operation, *args):
    for delay in (0.05, 0.1, 0.2, 0.4):
        try:
            return operation(*args)
        except PermissionError:
            time.sleep(delay)
    return operation(*args)


def checked_audio(path: Path, seconds: float, tolerance: float = 0.006) -> dict:
    try:
        metrics = retry_locked(wav_metrics, path)
    except (ValueError, EOFError, wave.Error) as exc:
        raise RuntimeError(f"Cannot read generated audio {path.name}: {exc}") from exc
    if abs(metrics["duration_seconds"] - seconds) > tolerance:
        raise RuntimeError(f"Unexpected WAV duration for {path.name}.")
    return metrics


def number(value, name: str, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return float(value)


def mic_number(microphone: Microphone) -> int:
    if not isinstance(microphone, str) or microphone not in MICROPHONES:
        raise ValueError("Unknown microphone. Use outside, engine_bay or cabin.")
    return MICROPHONES[microphone]


def control_sample(line: str, frames: int) -> dict:
    try:
        sample = json.loads(line)
    except ValueError as exc:
        raise RuntimeError("Firing Order returned invalid control telemetry.") from exc
    integers = ("engine_id", "frames", "gear", "microphone")
    flags = ("ignition_on", "running", "limiter", "shifting", "clutch_slip", "traction_active", "launch", "automatic",
             "traction_enabled", "auto_drive", "propeller", "shift_recommended", "launch_supported",
             "automatic_requested", "recording")
    readings = ("rpm", "speed_kmh", "throttle", "gas_pedal", "brake", "clutch_pedal", "map_ratio",
                "boost_bar", "power_kw", "torque_nm", "slip", "g", "volume", "throttle_target",
                "brake_target", "clutch_target")
    if (not isinstance(sample, dict) or sample.get("frames") != frames
            or any(type(sample.get(key)) is not int for key in integers)
            or any(type(sample.get(key)) is not bool for key in flags)
            or any(type(value := sample.get(key)) not in (float, int) or not math.isfinite(value)
                   for key in readings)
            or sample.get("shift") not in ("none", "ok", "at_end", "too_fast")):
        raise RuntimeError("Firing Order returned inconsistent control telemetry. Check the executable version.")
    sample["time_seconds"] = frames / RATE
    return sample


class EngineTools:
    def __init__(self, binary: Path, output_dir: Path, *, speakers_enabled: bool = False,
                 check_cancelled: Callable[[], None] | None = None):
        # These settings come from the local operator.
        self.binary = binary.expanduser().resolve()
        self.output_dir = output_dir.expanduser().resolve()
        self.speakers_enabled = speakers_enabled
        self.check_cancelled = check_cancelled
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise ValueError("FIRING_ORDER_BINARY must point to an executable Firing Order binary.")
        if os.name == "nt" and self.binary.suffix.lower() != ".exe":
            raise ValueError("FIRING_ORDER_BINARY must point to a native .exe on Windows.")

    @classmethod
    def from_env(cls, *, check_cancelled: Callable[[], None] | None = None) -> EngineTools:
        binary = os.environ.get("FIRING_ORDER_BINARY")
        if not binary:
            raise ValueError("Set FIRING_ORDER_BINARY to the absolute path of your Firing Order executable.")
        output = os.environ.get("FIRING_ORDER_OUTPUT_DIR", str(Path.home() / "FiringOrderMCP" / "renders"))
        return cls(Path(binary), Path(output), check_cancelled=check_cancelled,
                   speakers_enabled=os.environ.get("FIRING_ORDER_ENABLE_SPEAKERS") == "1")

    def _run(self, args: list[str], *, timeout: int = 15, cwd: Path | None = None,
             script: str | None = None, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
        command = [str(self.binary), *args]
        if self.check_cancelled:
            self.check_cancelled()
        try:
            with ExitStack() as stack:
                stdin = subprocess.DEVNULL
                if script is not None:
                    # A file avoids a blocking pipe write while Windows starts the simulator.
                    stdin = stack.enter_context(tempfile.TemporaryFile())
                    stdin.write(script.encode("ascii"))
                    stdin.seek(0)
                process = stack.enter_context(subprocess.Popen(
                    command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    encoding="utf-8", errors="replace", cwd=cwd or self.binary.parent,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                ))
                deadline = time.monotonic() + timeout
                try:
                    while True:
                        remaining = max(0, deadline - time.monotonic())
                        wait = min(remaining, CANCEL_POLL_SECONDS) if self.check_cancelled else remaining
                        try:
                            stdout, stderr = process.communicate(timeout=wait)
                            break
                        except subprocess.TimeoutExpired:
                            if time.monotonic() >= deadline:
                                raise
                            if self.check_cancelled:
                                self.check_cancelled()
                except BaseException:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()
                    raise
                result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Firing Order {args[0]} timed out after {timeout} seconds.") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not start Firing Order {args[0]}: {exc}") from exc
        if self.check_cancelled:
            self.check_cancelled()
        if result.returncode not in allowed:
            detail = (result.stderr.strip() or result.stdout.strip())[-1000:]
            raise RuntimeError(f"Firing Order {args[0]} exited with code {result.returncode}. {detail}".rstrip())
        return result

    def status(self) -> dict:
        version = self._run(["--version"]).stdout.strip()
        if not version.startswith("firing-order "):
            raise RuntimeError("Unexpected Firing Order --version response.")
        engines = self.list_engines()
        controls = self.machine_supported()
        return {"version": version, "engine_count": len(engines),
                "output_directory": str(self.output_dir), "max_render_seconds": MAX_SECONDS,
                "microphones": list(MICROPHONES), "machine_controls": controls,
                "speakers_enabled": controls and self.speakers_enabled}

    def machine_supported(self) -> bool:
        result = self._run(["--machine-version"], allowed=(0, 1))
        return result.returncode == 0 and result.stdout.strip() == MACHINE_VERSION

    def _require_machine(self) -> None:
        if not self.machine_supported():
            raise RuntimeError(f"This executable does not support machine protocol {MACHINE_VERSION}. "
                               "Use the protocol 3 executable described in the plugin README.")

    def cli_help(self) -> dict:
        return {"usage": self._run(["--help"]).stdout.strip(),
                "trace_usage": "--trace <n> <file.wav> [sec] [mic]",
                "machine_controls": self.machine_supported()}

    def list_engines(self) -> list[dict]:
        text = self._run(["--list"]).stdout
        engines = []
        for line in text.splitlines():
            if not line.strip():
                continue
            m = LIST_LINE.fullmatch(line)
            if not m:
                raise RuntimeError("Unrecognized engine list format; verify the upstream binary version.")
            engines.append({"id": int(m[1]), "name": m[2], "description": m[3]})
        if not engines or [e["id"] for e in engines] != list(range(1, len(engines) + 1)):
            raise RuntimeError("Firing Order returned an invalid engine list.")
        return engines

    @staticmethod
    def _engine(engines: list[dict], engine_id: int) -> dict:
        if type(engine_id) is not int or not 1 <= engine_id <= len(engines):
            raise ValueError("Unknown engine ID; call list_engines first.")
        return engines[engine_id - 1]

    @contextmanager
    def _output(self, *, cancellable: bool = True):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".render-", dir=self.output_dir))
        retain = False
        try:
            staging = temporary / "output"
            staging.mkdir()
            destination = self.output_dir / uuid.uuid4().hex
            yield staging, destination
            if cancellable and self.check_cancelled:
                self.check_cancelled()
            if destination.exists() or destination.is_symlink():
                raise RuntimeError("Output ID already exists.")
            retry_locked(staging.rename, destination)
        except OSError as exc:
            # Session saves already have a separate original drive.wav.
            if not cancellable or not staging.is_dir():
                raise
            retain = True
            message = (f"Could not publish audio. Files retained at {staging}. "
                       f"Release any lock and copy the files from that directory. {exc}")
            logger.error(message)
            raise RuntimeError(message) from exc
        finally:
            if not retain:
                try:
                    shutil.rmtree(temporary)
                except OSError as exc:
                    logger.warning("Could not remove output staging directory %s: %s", temporary, exc)

    def render(self, engine_id: int, seconds: float = 10,
               microphone: Microphone = "outside", telemetry: bool = True) -> dict:
        seconds = number(seconds, "seconds", 0.5, MAX_SECONDS)
        mic = mic_number(microphone)
        if type(telemetry) is not bool:
            raise ValueError("telemetry must be a boolean.")
        engine = self._engine(self.list_engines(), engine_id)
        with self._output() as (staging, destination):
            stdout = self._run(
                ["--trace" if telemetry else "--render", str(engine_id),
                 "engine.wav", str(seconds), str(mic)],
                timeout=180, cwd=staging,
            ).stdout
            metrics = checked_audio(staging / "engine.wav", seconds)
            peak = PEAK_LINE.search(stdout.strip())
            if not peak:
                raise RuntimeError("Firing Order did not report its render summary.")
            result = {"render_id": destination.name, "engine": engine, "microphone": microphone,
                      "requested_seconds": seconds, "wav_path": str(destination / "engine.wav"),
                      "audio": metrics, "simulated_peak_rpm": int(peak[1]),
                      "simulated_peak_power_kw": int(peak[2]),
                      "telemetry_path": None, "telemetry_rows": None}
            if telemetry:
                rows = [m.groups() for line in stdout.splitlines() if (m := TRACE_LINE.fullmatch(line))]
                if not rows:
                    raise RuntimeError("Firing Order did not return a recognized telemetry trace.")
                with retry_locked(lambda: (staging / "telemetry.csv").open("w", encoding="utf-8", newline="")) as file:
                    writer = csv.writer(file)
                    writer.writerow(TRACE_COLUMNS)
                    writer.writerows(rows)
                result.update({"telemetry_path": str(destination / "telemetry.csv"),
                               "telemetry_rows": len(rows)})
        return result

    def render_all(self, seconds: float = 3) -> dict:
        seconds = number(seconds, "seconds", 0.5, MAX_BATCH_SECONDS)
        engines = self.list_engines()
        filenames = [f'{engine["id"]:02d}_{engine["name"].replace(" ", "_")}.wav' for engine in engines]
        if any(re.search(r'[<>:"/\\|?*\x00-\x1f]', name) for name in filenames):
            raise RuntimeError("Engine name cannot be used as a portable WAV filename.")
        with self._output() as (staging, destination):
            self._run(["--render-all", ".", str(seconds)], timeout=300, cwd=staging)
            renders = []
            for engine, filename in zip(engines, filenames):
                if self.check_cancelled:
                    self.check_cancelled()
                audio = checked_audio(staging / filename, seconds)
                renders.append({"engine": engine, "wav_path": str(destination / filename), "audio": audio})
        return {"batch_id": destination.name, "microphone": "outside", "requested_seconds": seconds,
                "renders": renders}

    def self_test(self) -> dict:
        engines = self.list_engines()
        result = self._run(["--test"], timeout=300, allowed=(0, 1))
        lines = result.stdout.strip().splitlines()
        if len(lines) != len(engines) + 1 or lines[-1] not in ("All engines passed.", "Some engines failed."):
            raise RuntimeError("Unrecognized Firing Order test report. " + result.stderr.strip()[-1000:])
        reports = []
        for engine, line in zip(engines, lines):
            match = re.fullmatch(r"(ok|FAIL)\s+(.+?)\s+idle\s+(\d+) \(target\s+(\d+)\)\s+"
                                 r"top\s+(\d+) \(redline\s+(\d+)\)\s+loudness (" + NUMBER + ")", line)
            if not match or match[2] != engine["name"]:
                raise RuntimeError(f"Unrecognized self-test result for {engine['name']}. {line[:250]}")
            reports.append({"engine": engine, "passed": match[1] == "ok", "idle_rpm": int(match[3]),
                            "target_idle_rpm": int(match[4]), "top_rpm": int(match[5]),
                            "redline_rpm": int(match[6]), "loudness": float(match[7])})
        passed = all(report["passed"] for report in reports)
        if passed != (result.returncode == 0) or passed != (lines[-1] == "All engines passed."):
            raise RuntimeError("Inconsistent Firing Order self-test report.")
        return {"passed": passed, "engines": reports}

    def play(self, engine_id: int, seconds: float = 5,
             microphone: Microphone = "outside", volume: float = 0.25) -> dict:
        if not self.speakers_enabled:
            raise ValueError("Local speaker playback is disabled. The operator can set FIRING_ORDER_ENABLE_SPEAKERS=1.")
        seconds = number(seconds, "seconds", 0.5, MAX_PLAY_SECONDS)
        volume = number(volume, "volume", 0.001, 0.5)
        mic = mic_number(microphone)
        engine = self._engine(self.list_engines(), engine_id)
        self._require_machine()
        result = self._run(["--play", str(engine_id), str(seconds), str(mic), str(volume)],
                           timeout=math.ceil(seconds) + 8)
        if result.stdout.strip() != "Playback complete.":
            raise RuntimeError("Firing Order did not confirm playback completion.")
        return {"engine": engine, "seconds": seconds, "microphone": microphone,
                "volume": volume, "completed": True}

    def drive(self, engine_id: int, steps: list[dict]) -> dict:
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
            raise ValueError(f"Provide between 1 and {MAX_STEPS} drive steps.")
        engines = self.list_engines()
        self._engine(engines, engine_id)
        script = [f"engine {engine_id}"]
        expected = []
        total_frames = recording_frames = 0
        pedals = dict.fromkeys(PEDALS, 0.0)
        recording = False
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.keys() - STEP_FIELDS or "seconds" not in step:
                raise ValueError(f"Invalid fields in drive step {index}.")
            frames = round(number(step["seconds"], f"step {index} seconds", 0.01, MAX_SECONDS) * RATE)
            total_frames += frames
            if total_frames > MAX_SECONDS * RATE:
                raise ValueError(f"A drive is limited to {MAX_SECONDS} seconds total.")
            if "engine_id" in step:
                self._engine(engines, step["engine_id"])
                if engine_id != step["engine_id"]:
                    engine_id = step["engine_id"]
                    script.append(f"engine {engine_id}")
                    pedals = dict.fromkeys(PEDALS, 0.0)
            if any(pedal in step for pedal in PEDALS):
                for pedal in PEDALS:
                    if pedal in step:
                        pedals[pedal] = number(step[pedal], pedal, 0, 1)
                script.append("pedals " + " ".join(str(pedals[pedal]) for pedal in PEDALS))
            for key in (*BUTTONS, *SWITCHES):
                if key not in step:
                    continue
                if type(step[key]) is not bool:
                    raise ValueError(f"{key} must be a boolean.")
                if key in SWITCHES:
                    script.append(f"{key} {int(step[key])}")
                elif step[key]:
                    script.append("ignition" if key == "toggle_ignition" else key)
            if "record" in step:
                recording = step["record"]
            if "shift" in step:
                if step["shift"] not in ("up", "down"):
                    raise ValueError("shift must be up or down.")
                script.append("shift 1" if step["shift"] == "up" else "shift -1")
            if "microphone" in step:
                script.append(f'mic {mic_number(step["microphone"])}')
            if "volume" in step:
                script.append(f'volume {number(step["volume"], "volume", 0, 1.5)}')
            script.append(f"advance {frames}")
            expected.append((engine_id, total_frames, recording))
            if recording:
                recording_frames += frames
        script.append("quit")
        self._require_machine()

        def simulate(cwd: Path | None = None) -> list[dict]:
            output = self._run(["--control"], cwd=cwd, timeout=180, script="\n".join(script) + "\n").stdout
            lines = output.splitlines()
            if len(lines) != len(expected):
                raise RuntimeError("Firing Order returned an incomplete control trace.")
            trace = []
            for line, (selected, frame, recording) in zip(lines, expected):
                sample = control_sample(line, frame)
                if sample["engine_id"] != selected or sample["recording"] is not recording:
                    raise RuntimeError("Firing Order returned inconsistent control telemetry.")
                trace.append(sample)
            return trace

        result = {"seconds": total_frames / RATE, "telemetry": [], "render_id": None,
                  "wav_path": None, "audio": None}
        if recording_frames:
            with self._output() as (staging, destination):
                result.update(telemetry=simulate(staging), render_id=destination.name,
                              audio=checked_audio(staging / "drive.wav", recording_frames / RATE, 0.000001),
                              wav_path=str(destination / "drive.wav"))
        else:
            result["telemetry"] = simulate()
        return result

    def analyze(self, render_id: str) -> dict:
        if not isinstance(render_id, str) or not re.fullmatch(r"[0-9a-f]{32}", render_id):
            raise ValueError("Invalid render ID.")
        path = self.output_dir / render_id / "engine.wav"
        if not path.exists() and not path.is_symlink():
            path = path.with_name("drive.wav")
        if path.resolve() != path or not path.is_file():
            raise ValueError("No generated WAV for that render ID.")
        try:
            metrics = retry_locked(wav_metrics, path)
        except PermissionError as exc:
            raise RuntimeError(f"Cannot read {path}. Close any application locking the WAV, "
                               "check read permissions and retry analyze_render with the same ID.") from exc
        return {"render_id": render_id, "wav_path": str(path), **metrics}
