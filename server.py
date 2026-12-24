"""Local stdio MCP server; the C++ application stays independent of Python."""
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from typing_extensions import TypedDict

if __package__:
    from .drive_sessions import DriveSessions, MAX_ADVANCE_SECONDS
    from .engine_tools import EngineTools, Microphone, MAX_BATCH_SECONDS, MAX_PLAY_SECONDS, MAX_SECONDS, MAX_STEPS
else:
    from drive_sessions import DriveSessions, MAX_ADVANCE_SECONDS
    from engine_tools import EngineTools, Microphone, MAX_BATCH_SECONDS, MAX_PLAY_SECONDS, MAX_SECONDS, MAX_STEPS

EngineID = Annotated[int, Field(strict=True, ge=1)]
RenderSeconds = Annotated[float, Field(strict=True, ge=0.5, le=MAX_SECONDS, allow_inf_nan=False)]
Pedal = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
DriveID = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Volume = Annotated[float, Field(strict=True, ge=0, le=1.5, allow_inf_nan=False)]


class Status(TypedDict):
    version: str
    engine_count: int
    output_directory: str
    max_render_seconds: int
    microphones: list[str]
    machine_controls: bool
    speakers_enabled: bool


class Engine(TypedDict):
    id: int
    name: str
    description: str


class AudioMetrics(TypedDict):
    sample_rate_hz: int
    channels: int
    bits_per_sample: int
    duration_seconds: float
    peak_dbfs: float | None
    rms_dbfs: float | None
    full_scale_samples: int
    silent: bool


class Render(TypedDict):
    render_id: str
    engine: Engine
    microphone: Microphone
    requested_seconds: float
    wav_path: str
    audio: AudioMetrics
    simulated_peak_rpm: int
    simulated_peak_power_kw: int
    telemetry_path: str | None
    telemetry_rows: int | None


class Analysis(AudioMetrics):
    render_id: str
    wav_path: str


class Help(TypedDict):
    usage: str
    trace_usage: str
    machine_controls: bool


class BatchWav(TypedDict):
    engine: Engine
    wav_path: str
    audio: AudioMetrics


class Batch(TypedDict):
    batch_id: str
    microphone: Literal["outside"]
    requested_seconds: float
    renders: list[BatchWav]


class EngineTest(TypedDict):
    engine: Engine
    passed: bool
    idle_rpm: int
    target_idle_rpm: int
    top_rpm: int
    redline_rpm: int
    loudness: float


class TestReport(TypedDict):
    passed: bool
    engines: list[EngineTest]


class DriveStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: Annotated[float, Field(strict=True, ge=0.01, le=MAX_SECONDS, allow_inf_nan=False)]
    engine_id: EngineID | None = None
    throttle: Pedal | None = None
    brake: Pedal | None = None
    clutch: Pedal | None = None
    blip: StrictBool | None = None
    shift: Literal["up", "down"] | None = None
    toggle_ignition: StrictBool | None = None
    automatic: StrictBool | None = None
    traction: StrictBool | None = None
    auto_drive: StrictBool | None = None
    microphone: Microphone | None = None
    volume: Volume | None = None
    record: StrictBool | None = None


class DriveTelemetry(TypedDict):
    engine_id: int
    frames: int
    time_seconds: float
    rpm: float
    gear: int
    speed_kmh: float
    throttle: float
    gas_pedal: float
    brake: float
    clutch_pedal: float
    map_ratio: float
    boost_bar: float
    power_kw: float
    torque_nm: float
    slip: float
    g: float
    ignition_on: bool
    running: bool
    limiter: bool
    shifting: bool
    clutch_slip: bool
    traction_active: bool
    launch: bool
    automatic: bool
    traction_enabled: bool
    auto_drive: bool
    propeller: bool
    shift_recommended: bool
    launch_supported: bool
    throttle_target: float
    brake_target: float
    clutch_target: float
    automatic_requested: bool
    microphone: int
    volume: float
    recording: bool
    shift: Literal["none", "ok", "at_end", "too_fast"]


class Drive(TypedDict):
    seconds: float
    telemetry: list[DriveTelemetry]
    render_id: str | None
    wav_path: str | None
    audio: AudioMetrics | None


class Playback(TypedDict):
    engine: Engine
    seconds: float
    microphone: Microphone
    volume: float
    completed: bool


class OpenDrive(TypedDict):
    drive_id: str
    telemetry: DriveTelemetry


class ClosedDrive(TypedDict):
    drive_id: str
    seconds: float
    render_id: str | None
    wav_path: str | None
    audio: AudioMetrics | None


sessions = DriveSessions()


@asynccontextmanager
async def lifespan(server):
    # Discover once per stdio process so stock clients only see usable tools.
    tools = EngineTools.from_env()
    if not await anyio.to_thread.run_sync(tools.machine_supported):
        stock = {"status", "cli_help", "list_engines", "render_engine",
                 "render_all_engines", "analyze_render", "test_engines"}
        for tool in await server.list_tools():
            if tool.name not in stock:
                server.remove_tool(tool.name)
    try:
        yield None
    finally:
        sessions.shutdown()


mcp = FastMCP("Firing Order", lifespan=lifespan)
read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
local_effect = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                               idempotentHint=False, openWorldHint=False)
# A long batch must leave the drive responsive until its idle deadline.
limit = anyio.CapacityLimiter(1)
drive_limit = anyio.CapacityLimiter(1)


async def run_worker(function, *args, limiter):
    try:
        return await anyio.to_thread.run_sync(function, *args, limiter=limiter)
    finally:
        # Deliver cancellation deferred by the worker before the SDK sends a response.
        await anyio.lowlevel.checkpoint()


async def call(method: str, *args):
    def invoke():
        tools = EngineTools.from_env(check_cancelled=anyio.from_thread.check_cancelled)
        return getattr(tools, method)(*args)
    return await run_worker(invoke, limiter=limit)


async def operate(drive_id: str, action: str, value=None):
    return await run_worker(sessions.operate, drive_id, action, value, limiter=drive_limit)


@mcp.tool(annotations=read_only)
async def status() -> Status:
    """Check configured Firing Order executable, version and output directory."""
    return await call("status")


@mcp.tool(annotations=read_only)
async def list_engines() -> list[Engine]:
    """List available engines, IDs and descriptions from the actual executable."""
    return await call("list_engines")


@mcp.tool(annotations=read_only)
async def cli_help() -> Help:
    """Return the executable's help, trace syntax and machine protocol availability."""
    return await call("cli_help")


@mcp.tool(annotations=local_effect)
async def render_engine(
    engine_id: EngineID,
    seconds: RenderSeconds = 10,
    microphone: Microphone = "outside",
    telemetry: StrictBool = True,
) -> Render:
    """Render the automatic-drive demo to a new WAV with measurements and optional telemetry CSV."""
    return await call("render", engine_id, seconds, microphone, telemetry)


@mcp.tool(annotations=local_effect)
async def render_all_engines(
    seconds: Annotated[float, Field(strict=True, ge=0.5, le=MAX_BATCH_SECONDS, allow_inf_nan=False)] = 3,
) -> Batch:
    """Render the automatic-drive demos for every engine from the outside microphone."""
    return await call("render_all", seconds)


@mcp.tool(annotations=read_only)
async def test_engines() -> TestReport:
    """Run the executable's self-test and return idle, redline and loudness results for every engine."""
    return await call("self_test")


@mcp.tool(annotations=local_effect)
async def drive_engine(
    engine_id: EngineID,
    steps: Annotated[list[DriveStep], Field(min_length=1, max_length=MAX_STEPS)],
) -> Drive:
    """Drive an engine with timed control steps and return telemetry at each step end.

    Controls retain their values between steps. Set pedals to zero to release them.
    Combine throttle and brake in first gear for launch control on supported engines.
    Set record true to capture a step's audio and false to pause recording.
    A drive lasts up to 60 seconds and stops after the last step.
    Use play_engine for local speakers.
    """
    return await call("drive", engine_id, [step.model_dump(exclude_none=True) for step in steps])


@mcp.tool(annotations=local_effect)
async def start_drive(engine_id: EngineID) -> OpenDrive:
    """Open a headless drive with the ignition already on, and return its ID.

    Use advance_drive to let the engine crank and simulate time. Use stop_drive to close.
    """
    created_id = None

    def start():
        nonlocal created_id
        tools = EngineTools.from_env(check_cancelled=anyio.from_thread.check_cancelled)
        result = sessions.start(tools, engine_id)
        created_id = result["drive_id"]
        return result

    # Keep the drive slot until a cancelled creation has been rolled back.
    async with drive_limit:
        try:
            return await run_worker(start, limiter=None)
        except anyio.get_cancelled_exc_class():
            if created_id is not None:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(sessions.abort_start, created_id)
            raise


@mcp.tool(annotations=local_effect)
async def select_drive_engine(drive_id: DriveID, engine_id: EngineID) -> OpenDrive:
    """Select an engine inside the open drive. Changing engines resets the pedals."""
    return await operate(drive_id, "engine", engine_id)


@mcp.tool(annotations=local_effect)
async def set_throttle(drive_id: DriveID, level: Pedal) -> OpenDrive:
    """Set and hold the throttle target from 0 to 1. Set zero to release it."""
    return await operate(drive_id, "throttle", level)


@mcp.tool(annotations=local_effect)
async def set_brake(drive_id: DriveID, level: Pedal) -> OpenDrive:
    """Set and hold the brake target. Set zero to release it."""
    return await operate(drive_id, "brake", level)


@mcp.tool(annotations=local_effect)
async def set_clutch(drive_id: DriveID, level: Pedal) -> OpenDrive:
    """Set the clutch pedal target. Zero releases it and one presses it fully."""
    return await operate(drive_id, "clutch", level)


@mcp.tool(annotations=local_effect)
async def blip_throttle(drive_id: DriveID) -> OpenDrive:
    """Schedule a 0.22-second throttle blip in the open drive."""
    return await operate(drive_id, "blip")


@mcp.tool(annotations=local_effect)
async def shift_gear(drive_id: DriveID, direction: Literal["up", "down"]) -> OpenDrive:
    """Request a manual gear change. Check telemetry.shift for the engine's response."""
    return await operate(drive_id, "shift", direction)


@mcp.tool(annotations=local_effect)
async def toggle_ignition(drive_id: DriveID) -> OpenDrive:
    """Switch the ignition once and return ignition_on. A new drive starts with ignition on.

    Advance the drive to let the engine start or spin down.
    """
    return await operate(drive_id, "ignition")


@mcp.tool(annotations=local_effect)
async def set_automatic_gearbox(drive_id: DriveID, enabled: StrictBool) -> OpenDrive:
    """Enable or disable automatic shifting during manual driving."""
    return await operate(drive_id, "automatic", enabled)


@mcp.tool(annotations=local_effect)
async def set_traction_control(drive_id: DriveID, enabled: StrictBool) -> OpenDrive:
    """Enable or disable traction control for the open drive."""
    return await operate(drive_id, "traction", enabled)


@mcp.tool(annotations=local_effect)
async def set_auto_drive(drive_id: DriveID, enabled: StrictBool) -> OpenDrive:
    """Enable or disable the simulator's auto-driver in the open drive."""
    return await operate(drive_id, "auto_drive", enabled)


@mcp.tool(annotations=local_effect)
async def set_microphone(drive_id: DriveID, microphone: Microphone) -> OpenDrive:
    """Choose the microphone for the open drive and its recording."""
    return await operate(drive_id, "mic", microphone)


@mcp.tool(annotations=local_effect)
async def set_volume(drive_id: DriveID, volume: Volume) -> OpenDrive:
    """Set the open drive's recording level from 0 to 1.5."""
    return await operate(drive_id, "volume", volume)


@mcp.tool(annotations=local_effect)
async def set_drive_recording(drive_id: DriveID, enabled: StrictBool) -> OpenDrive:
    """Start, pause or resume recording simulated time. Stop the drive to save the WAV."""
    return await operate(drive_id, "record", enabled)


@mcp.tool(annotations=local_effect)
async def launch_control(drive_id: DriveID, stage: StrictBool) -> OpenDrive:
    """Hold brake and throttle in first gear when stage is true. Advance to engage, then pass false to release."""
    return await operate(drive_id, "launch", stage)


@mcp.tool(annotations=read_only)
async def drive_telemetry(drive_id: DriveID) -> OpenDrive:
    """Read the open drive's current gauges and commanded settings without advancing it."""
    return await operate(drive_id, "telemetry")


@mcp.tool(annotations=local_effect)
async def advance_drive(
    drive_id: DriveID,
    seconds: Annotated[float, Field(strict=True, ge=0.01, le=MAX_ADVANCE_SECONDS, allow_inf_nan=False)],
) -> OpenDrive:
    """Simulate up to five seconds in the open drive and return the updated gauges."""
    return await operate(drive_id, "advance", seconds)


@mcp.tool(annotations=local_effect)
async def stop_drive(drive_id: DriveID) -> ClosedDrive:
    """Close the drive and save its recorded segments as a new WAV if it recorded any frames."""
    return await run_worker(sessions.stop, drive_id, limiter=drive_limit)


@mcp.tool(annotations=local_effect)
async def play_engine(
    engine_id: EngineID,
    seconds: Annotated[float, Field(strict=True, ge=0.5, le=MAX_PLAY_SECONDS, allow_inf_nan=False)] = 5,
    microphone: Microphone = "outside",
    volume: Annotated[float, Field(strict=True, ge=0.001, le=0.5, allow_inf_nan=False)] = 0.25,
) -> Playback:
    """Play a short, audible auto-drive demo on the server computer's default output device.

    Call only when the user asks for audible playback. Requires operator opt-in.
    """
    return await call("play", engine_id, seconds, microphone, volume)


@mcp.tool(annotations=read_only)
async def analyze_render(render_id: str) -> Analysis:
    """Measure a single-engine demo WAV or recorded drive by its render ID."""
    return await call("analyze", render_id)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
