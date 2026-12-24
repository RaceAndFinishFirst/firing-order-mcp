"""A bounded, pipe-controlled simulator process for each active MCP drive."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread, Timer

if __package__:
    from .engine_tools import CANCEL_POLL_SECONDS, EngineTools, MAX_SECONDS, RATE, checked_audio, control_sample, mic_number, number, retry_locked
else:
    from engine_tools import CANCEL_POLL_SECONDS, EngineTools, MAX_SECONDS, RATE, checked_audio, control_sample, mic_number, number, retry_locked

logger = logging.getLogger(__name__)

MAX_ADVANCE_SECONDS = 5
MAX_OPERATIONS = 300
IDLE_SECONDS = 60
LIFETIME_SECONDS = 300


class DriveProcess:
    def __init__(self, tools: EngineTools, engines: list[dict]):
        self.tools = tools
        self.engines = engines
        self.id = uuid.uuid4().hex
        self.frames = self.recorded_frames = self.operations = 0
        self.sample: dict = {}
        tools.output_dir.mkdir(parents=True, exist_ok=True)
        # Failed saves must survive object destruction and server shutdown.
        self.cwd = Path(tempfile.mkdtemp(prefix=".drive-", dir=tools.output_dir))
        self.keep_recording = False
        self.finished = False
        self.errors = self.cwd / "stderr.log"
        self.replies: SimpleQueue[str | None] = SimpleQueue()
        try:
            with self.errors.open("wb") as stderr:
                self.process = subprocess.Popen(
                    [str(tools.binary), "--control"], cwd=self.cwd, stderr=stderr,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
        except OSError as exc:
            self.cleanup()
            raise RuntimeError(f"Could not start the Firing Order drive: {exc}") from exc
        self.reader = Thread(target=self._read, daemon=True)
        try:
            self.reader.start()
        except RuntimeError:
            self.process.kill()
            self.process.communicate()
            self.cleanup()
            raise

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                self.replies.put(line)
        finally:
            self.replies.put(None)

    def _failure(self, message: str) -> RuntimeError:
        try:
            with self.errors.open("rb") as file:
                file.seek(max(0, self.errors.stat().st_size - 1000))
                detail = file.read().decode("utf-8", errors="replace").strip()
        except OSError as exc:
            detail = f"Simulator diagnostics unavailable ({exc})."
        if self.recorded_frames or (self.cwd / 'drive.wav').is_file():
            self.keep_recording = True
            message += (f" Recording data retained at {self.cwd / 'drive.wav'}. "
                        "Copy it before recovery. The WAV header or samples may be incomplete.")
            logger.error(message)
        return RuntimeError(f"{message} {detail}".rstrip())

    def exchange(self, command: str, *, frames: int = 0, remaining: float = 30) -> dict:
        if self.operations >= MAX_OPERATIONS:
            raise ValueError("The drive has reached its control-operation limit. Stop it to save any recording.")
        self.operations += 1
        try:
            self.process.stdin.write(command + "\n" if frames else command + "\nsnapshot\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + min(remaining, 30 if frames else 10)
            while True:
                if self.tools.check_cancelled:
                    self.tools.check_cancelled()
                remaining = max(0, deadline - time.monotonic())
                wait = min(remaining, CANCEL_POLL_SECONDS) if self.tools.check_cancelled else remaining
                try:
                    line = self.replies.get(timeout=wait)
                    break
                except Empty as exc:
                    if time.monotonic() >= deadline:
                        raise self._failure("The Firing Order drive timed out.") from exc
        except OSError as exc:
            raise self._failure("The Firing Order drive stopped responding.") from exc
        if line is None:
            raise self._failure("The Firing Order drive exited before replying.")
        sample = control_sample(line, self.frames + frames)
        if frames and sample["recording"]:
            self.recorded_frames += frames
        self.frames += frames
        self.sample = sample
        return self.reply()

    def reply(self) -> dict:
        return {"drive_id": self.id, "telemetry": self.sample}

    def finish(self) -> dict:
        try:
            self.process.stdin.write("quit\n")
            self.process.stdin.flush()
            self.process.stdin.close()
            code = self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._failure("Could not close the Firing Order drive.") from exc
        if code:
            raise self._failure(f"The Firing Order drive exited with code {code}.")
        result = {"drive_id": self.id, "seconds": self.frames / RATE,
                  "render_id": None, "wav_path": None, "audio": None}
        if self.recorded_frames:
            wav = self.cwd / "drive.wav"
            self.keep_recording = True
            try:
                with self.tools._output(cancellable=False) as (staging, destination):
                    # Windows readers can allow copying while denying a rename.
                    copy = staging / wav.name
                    retry_locked(shutil.copyfile, wav, copy)
                    metrics = checked_audio(copy, self.recorded_frames / RATE, 0.000001)
            except (OSError, RuntimeError) as exc:
                message = (f"Drive closed. Could not publish the recording. Original retained at {wav}. "
                           f"After releasing any file lock, copy that WAV to recover it. {exc}")
                logger.error(message)
                raise RuntimeError(message) from exc
            self.keep_recording = False
            logger.info("Drive %s recording saved at %s", self.id, destination / wav.name)
            result.update(render_id=destination.name, wav_path=str(destination / wav.name), audio=metrics)
        self.finished = True
        return result

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        elif not self.finished and not self.keep_recording:
            self._failure("Simulator exited before drive cleanup.")
        self.process.wait(timeout=5)
        self.reader.join(timeout=1)
        for pipe in (self.process.stdin, self.process.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        if not self.keep_recording:
            self.cleanup()

    def cleanup(self) -> None:
        try:
            shutil.rmtree(self.cwd)
        except OSError as exc:
            logger.warning("Could not remove drive staging directory %s: %s", self.cwd, exc)


class DriveSessions:
    def __init__(self, *, idle_seconds: float = IDLE_SECONDS, lifetime_seconds: float = LIFETIME_SECONDS):
        self.lock = Lock()
        self.active: DriveProcess | None = None
        self.timer: Timer | None = None
        self.timer_generation = 0
        self.idle_seconds = idle_seconds
        self.lifetime_seconds = lifetime_seconds
        self.deadline = self.expires_at = 0.0

    def _discard(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.active:
            session, self.active = self.active, None
            session.close()

    def _expire(self, session: DriveProcess, generation: int) -> None:
        with self.lock:
            if self.active is not session or generation != self.timer_generation:
                return
            remaining = self.expires_at - time.monotonic()
            if remaining > 0:
                self._schedule_expiry(session, remaining)
            else:
                self._discard()

    def _schedule_expiry(self, session: DriveProcess, remaining: float) -> None:
        if self.timer:
            self.timer.cancel()
        self.timer_generation += 1
        self.timer = Timer(remaining, self._expire, args=(session, self.timer_generation))
        self.timer.daemon = True
        self.timer.start()

    def _arm(self, session: DriveProcess) -> None:
        now = time.monotonic()
        self.expires_at = min(self.deadline, now + self.idle_seconds)
        self._schedule_expiry(session, max(0, self.expires_at - now))

    def _get(self, drive_id: str) -> DriveProcess:
        if self.active and time.monotonic() >= self.expires_at:
            self._discard()
        if not self.active or self.active.id != drive_id:
            raise ValueError("Unknown or expired drive ID. Start a new drive.")
        if self.active.process.poll() is not None:
            error = self.active._failure("The Firing Order drive has exited.")
            self._discard()
            raise error
        return self.active

    def start(self, tools: EngineTools, engine_id: int) -> dict:
        with self.lock:
            if self.active and time.monotonic() >= self.expires_at:
                self._discard()
            if self.active and self.active.process.poll() is not None:
                logger.warning("%s", self.active._failure("Previous drive exited unexpectedly."))
                self._discard()
            if self.active:
                raise ValueError("A drive is already open. Stop it before starting another.")
            engines = tools.list_engines()
            tools._engine(engines, engine_id)
            tools._require_machine()
            session = self.active = DriveProcess(tools, engines)
            try:
                result = session.exchange(f"engine {engine_id}")
                if result["telemetry"]["engine_id"] != engine_id:
                    raise RuntimeError("Firing Order did not select the requested engine.")
                session.operations = 0
                self.deadline = time.monotonic() + self.lifetime_seconds
                self._arm(session)
                return result
            except BaseException:
                self._discard()
                raise

    def operate(self, drive_id: str, action: str, value=None) -> dict:
        with self.lock:
            session = self._get(drive_id)
            frames = 0
            if action == "advance":
                frames = round(number(value, "seconds", 0.01, MAX_ADVANCE_SECONDS) * RATE)
                if session.frames + frames > MAX_SECONDS * RATE:
                    raise ValueError(f"A drive is limited to {MAX_SECONDS} seconds total.")
                command = f"advance {frames}"
            elif action == "telemetry":
                self._arm(session)
                return session.reply()
            elif action == "engine":
                session.tools._engine(session.engines, value)
                command = f"engine {value}"
            elif action in ("throttle", "brake", "clutch", "volume"):
                command = f"{action} {number(value, action, 0, 1.5 if action == 'volume' else 1)}"
            elif action == "shift":
                if value not in ("up", "down"):
                    raise ValueError("shift must be up or down.")
                command = "shift 1" if value == "up" else "shift -1"
            elif action in ("ignition", "blip"):
                command = action
            elif action in ("automatic", "traction", "auto_drive", "record"):
                if type(value) is not bool:
                    raise ValueError(f"{action} must be a boolean.")
                command = f"{action} {int(value)}"
            elif action == "mic":
                command = f"mic {mic_number(value)}"
            elif action == "launch":
                sample = session.sample
                if value is True:
                    if (not sample["launch_supported"] or sample["gear"] != 1 or sample["shifting"]
                            or not sample["running"] or sample["speed_kmh"] >= 2.5):
                        raise ValueError("Stage a launch with a supported engine running, nearly stopped, in first gear.")
                    command = "pedals 1 0.85 0"
                elif value is False and sample["launch"]:
                    command = "brake 0"
                else:
                    raise ValueError("Advance the drive until launch control engages before releasing the brake.")
            else:
                raise ValueError("Unknown drive operation.")
            try:
                result = session.exchange(command, frames=frames,
                                          remaining=max(0, self.deadline - time.monotonic()))
            except ValueError:
                raise
            except BaseException:
                self._discard()
                raise
            self._arm(session)
            return result

    def stop(self, drive_id: str) -> dict:
        with self.lock:
            session = self._get(drive_id)
            try:
                return session.finish()
            finally:
                self._discard()

    def abort_start(self, drive_id: str) -> None:
        with self.lock:
            if self.active and self.active.id == drive_id:
                self._discard()

    def shutdown(self) -> None:
        with self.lock:
            self._discard()
