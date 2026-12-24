"""Real stdio client/server and upstream executable integration tests."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.shared.exceptions import McpError
    from mcp.types import CancelledNotification, CancelledNotificationParams, ClientNotification
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise
    ClientSession = None

SERVER = Path(__file__).resolve().parents[1] / "server.py"


@unittest.skipUnless(ClientSession, "The optional MCP SDK is unavailable.")
@unittest.skipUnless(os.getenv("FIRING_ORDER_BINARY"), "Set FIRING_ORDER_BINARY to a built executable.")
class MCPIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_drive_controls_and_stop_during_render(self):
        import threading
        from unittest.mock import patch
        sys.path.insert(0, str(SERVER.parent))
        import server

        sessions = server.DriveSessions(idle_seconds=0.6)
        self.addCleanup(sessions.shutdown)
        entered = threading.Event()
        release = threading.Event()
        render = server.EngineTools.render

        def slow_render(tools, *args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Render barrier timed out")
            return render(tools, *args)

        with tempfile.TemporaryDirectory() as output:
            with patch.dict(os.environ, FIRING_ORDER_OUTPUT_DIR=output), patch.object(server, "sessions", sessions), \
                    patch.object(server.EngineTools, "render", slow_render):
                drive_id = (await server.start_drive(1))["drive_id"]
                pending = asyncio.create_task(server.render_engine(1, 0.5))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    await server.set_drive_recording(drive_id, True)
                    for _ in range(4):
                        await asyncio.sleep(0.2)
                        await server.advance_drive(drive_id, 0.05)
                    stopped = await server.stop_drive(drive_id)
                    self.assertFalse(pending.done())
                    self.assertEqual(stopped["audio"]["duration_seconds"], 0.2)
                finally:
                    release.set()
                    await pending
                    sessions.shutdown()

    async def test_cancel_start_after_native_creation(self):
        script = """
import os, time
from pathlib import Path
import server
root = Path(os.environ["FIRING_ORDER_OUTPUT_DIR"])
start = server.sessions.start
def gated(*args):
    result = start(*args)
    if not (root / "entered").exists():
        (root / "entered").touch()
        deadline = time.monotonic() + 8
        while not (root / "resume").exists():
            if time.monotonic() > deadline:
                raise RuntimeError("start barrier timed out")
            time.sleep(.01)
    return result
server.sessions.start = gated
server.mcp.run(transport="stdio")
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            params = StdioServerParameters(command=sys.executable, args=["-B", "-c", script],
                                           cwd=str(SERVER.parent),
                                           env={**os.environ, "FIRING_ORDER_OUTPUT_DIR": str(root),
                                                "FIRING_ORDER_BINARY": str(Path(os.environ["FIRING_ORDER_BINARY"]).resolve())})
            async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                await client.initialize()
                async with asyncio.timeout(12):
                    request = client._request_id
                    pending = asyncio.create_task(client.call_tool("start_drive", {"engine_id": 1}))
                    while not (root / "entered").exists():
                        await asyncio.sleep(.01)
                    try:
                        await client.send_notification(ClientNotification(CancelledNotification(
                            params=CancelledNotificationParams(requestId=request))))
                        with self.assertRaisesRegex(McpError, "Request cancelled"):
                            await pending
                    finally:
                        (root / "resume").touch()
                    fresh = await client.call_tool("start_drive", {"engine_id": 1})
                    self.assertFalse(fresh.isError, fresh.content)
                    stopped = await client.call_tool("stop_drive", {"drive_id": fresh.structuredContent["drive_id"]})
                    self.assertFalse(stopped.isError, stopped.content)
                    self.assertFalse(list(root.glob(".drive-*")))

    async def test_cancel_save_and_analysis(self):
        # Signal from inside the worker so cancellation cannot race dispatch.
        script = """
import os, time
from pathlib import Path
import server, engine_tools, drive_sessions
root = Path(os.environ["FIRING_ORDER_OUTPUT_DIR"])
original = engine_tools.wav_metrics
def gated(path):
    (root / "entered").touch()
    deadline = time.monotonic() + 8
    while not (root / "resume").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("test barrier timed out")
        time.sleep(.01)
    if (root / "fail").exists():
        raise PermissionError("save blocked")
    return original(path)
engine_tools.wav_metrics = gated
server.mcp.run(transport="stdio")
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            params = StdioServerParameters(command=sys.executable, args=["-B", "-c", script],
                                           cwd=str(SERVER.parent),
                                           env={**os.environ, "FIRING_ORDER_OUTPUT_DIR": str(root),
                                                "FIRING_ORDER_BINARY": str(Path(os.environ["FIRING_ORDER_BINARY"]).resolve())})
            with (root / "server.log").open("w") as log:
                async with stdio_client(params, errlog=log) as pipes, ClientSession(*pipes) as client:
                    await client.initialize()

                    async def call(name, **args):
                        result = await client.call_tool(name, args)
                        self.assertFalse(result.isError, result.content)
                        return result.structuredContent

                    async def cancel(name, **args):
                        for flag in ("entered", "resume"):
                            (root / flag).unlink(missing_ok=True)
                        request = client._request_id
                        pending = asyncio.create_task(client.call_tool(name, args))
                        async with asyncio.timeout(10):
                            while not (root / "entered").exists():
                                if pending.done():
                                    self.fail(str(pending.result()))
                                await asyncio.sleep(.01)
                            try:
                                await client.send_notification(ClientNotification(CancelledNotification(
                                    params=CancelledNotificationParams(requestId=request))))
                                with self.assertRaisesRegex(McpError, "Request cancelled"):
                                    await pending
                            finally:
                                (root / "resume").touch()
                            await call("status")

                    async def record():
                        drive = await call("start_drive", engine_id=1)
                        key = drive["drive_id"]
                        await call("set_drive_recording", drive_id=key, enabled=True)
                        await call("advance_drive", drive_id=key, seconds=0.5)
                        return key

                    await cancel("stop_drive", drive_id=await record())
                    key = await record()
                    saved, = root.glob("[0-9a-f]*/drive.wav")
                    data = saved.read_bytes()
                    await cancel("analyze_render", render_id=saved.parent.name)
                    self.assertEqual(saved.read_bytes(), data)
                    analysis = await call("analyze_render", render_id=saved.parent.name)
                    self.assertEqual(analysis["duration_seconds"], 0.5)
                    (root / "fail").touch()
                    await cancel("stop_drive", drive_id=key)
                    fresh = await call("start_drive", engine_id=1)
                    await call("stop_drive", drive_id=fresh["drive_id"])
            retained, = root.glob(".drive-*/drive.wav")
            self.assertEqual(retained.read_bytes(), data)
            logs = (root / "server.log").read_text(errors="replace")
            self.assertIn(str(retained), logs)
            self.assertNotIn("Request already responded to", logs)

    async def test_end_to_end(self):
        binary = Path(os.environ["FIRING_ORDER_BINARY"]).resolve()
        with tempfile.TemporaryDirectory(prefix="firing order test ") as output:
            params = StdioServerParameters(
                command=sys.executable, args=["-B", str(SERVER)],
                env={**os.environ, "FIRING_ORDER_BINARY": str(binary),
                     "FIRING_ORDER_OUTPUT_DIR": output, "FIRING_ORDER_ENABLE_SPEAKERS": "0"},
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    self.assertEqual({tool.name for tool in listing.tools},
                                     {"status", "list_engines", "cli_help", "render_engine",
                                      "render_all_engines", "test_engines", "drive_engine",
                                      "play_engine", "analyze_render",
                                      "start_drive", "select_drive_engine", "set_throttle",
                                      "set_brake", "set_clutch", "blip_throttle", "shift_gear",
                                      "toggle_ignition", "set_automatic_gearbox", "set_traction_control",
                                      "set_auto_drive", "set_microphone", "set_volume", "set_drive_recording",
                                      "launch_control", "drive_telemetry", "advance_drive", "stop_drive"})

                    async def call(name, args):
                        result = await session.call_tool(name, args)
                        self.assertFalse(result.isError, result.content)
                        return result.structuredContent
                    status = await call("status", {})
                    self.assertTrue(status["version"].startswith("firing-order "))
                    self.assertTrue(status["machine_controls"])
                    self.assertIn("--trace", (await call("cli_help", {}))["trace_usage"])
                    engines = (await call("list_engines", {}))["result"]
                    self.assertEqual(status["engine_count"], len(engines))
                    self.assertEqual([engine["id"] for engine in engines], list(range(1, len(engines) + 1)))
                    self.assertIn("Muscle V8", {engine["name"] for engine in engines})
                    result = await call("render_engine", {
                        "engine_id": 1, "seconds": 1.0, "microphone": "cabin",
                        "telemetry": True,
                    })
                    self.assertTrue(Path(result["wav_path"]).is_file())
                    self.assertTrue(Path(result["telemetry_path"]).is_file())
                    self.assertGreater(result["telemetry_rows"], 0)
                    self.assertAlmostEqual(result["audio"]["duration_seconds"], 1, places=2)
                    self.assertEqual(result["audio"]["sample_rate_hz"], 48000)
                    self.assertFalse(result["audio"]["silent"])
                    self.assertEqual(Path(result["wav_path"]).parent.parent, Path(output).resolve())
                    analysis = await call("analyze_render", {"render_id": result["render_id"]})
                    self.assertEqual(analysis["rms_dbfs"], result["audio"]["rms_dbfs"])
                    second = await call("render_engine", {
                        "engine_id": 1, "seconds": 0.5, "microphone": "engine_bay",
                        "telemetry": False,
                    })
                    self.assertNotEqual(second["render_id"], result["render_id"])
                    self.assertIsNone(second["telemetry_path"])
                    drive = await call("drive_engine", {"engine_id": 1, "steps": [
                        {"seconds": 0.1, "microphone": "cabin", "record": True},
                        {"seconds": 0.1, "throttle": 0.6, "record": False},
                    ]})
                    self.assertEqual(len(drive["telemetry"]), 2)
                    self.assertEqual(drive["telemetry"][0]["microphone"], 2)
                    self.assertIs(drive["telemetry"][0]["propeller"], False)
                    self.assertIs(drive["telemetry"][0]["shift_recommended"], False)
                    self.assertAlmostEqual(drive["audio"]["duration_seconds"], 0.1)
                    batch = await call("render_all_engines", {"seconds": 0.5})
                    self.assertEqual([entry["engine"] for entry in batch["renders"]], engines)
                    test_report = await call("test_engines", {})
                    self.assertEqual([entry["engine"] for entry in test_report["engines"]], engines)
                    self.assertTrue(test_report["passed"])
                    for invalid in (
                        {"engine_id": 999, "seconds": 1},
                        {"engine_id": 1, "seconds": 61},
                        {"engine_id": 1, "seconds": -1},
                        {"engine_id": 1, "microphone": "invalid"},
                        {"engine_id": "1; echo bad"},
                    ):
                        self.assertTrue((await session.call_tool("render_engine", invalid)).isError)
                    self.assertTrue((await session.call_tool("analyze_render", {"render_id": "../file"})).isError)
                    for step in ({"seconds": 0.1, "throttle": "0.8"},
                                 {"seconds": 0.1, "record": 1}, {"seconds": 0.1, "unknown": True}):
                        result = await session.call_tool("drive_engine", {"engine_id": 1, "steps": [step]})
                        self.assertTrue(result.isError)
                    self.assertTrue((await session.call_tool("play_engine", {"engine_id": 1})).isError)

                    opened = await call("start_drive", {"engine_id": 1})
                    drive_id = opened["drive_id"]
                    self.assertTrue(opened["telemetry"]["ignition_on"])
                    self.assertFalse(opened["telemetry"]["running"])

                    async def control(name, **args):
                        result = await call(name, {"drive_id": drive_id, **args})
                        return result["telemetry"]

                    self.assertTrue((await session.call_tool("start_drive", {"engine_id": 2})).isError)
                    self.assertTrue((await session.call_tool("launch_control", {
                        "drive_id": drive_id, "stage": True,
                    })).isError)
                    self.assertEqual((await control("set_throttle", level=0.2))["throttle_target"], 0.2)
                    self.assertEqual((await control("set_brake", level=0.3))["brake_target"], 0.3)
                    self.assertEqual((await control("set_clutch", level=1))["clutch_target"], 1)
                    self.assertEqual((await control("set_volume", volume=0.5))["volume"], 0.5)
                    self.assertEqual((await control("set_microphone", microphone="cabin"))["microphone"], 2)
                    self.assertTrue((await control("set_automatic_gearbox", enabled=True))["automatic_requested"])
                    self.assertFalse((await control("set_traction_control", enabled=False))["traction_enabled"])
                    self.assertTrue((await control("set_auto_drive", enabled=True))["auto_drive"])
                    self.assertFalse((await control("blip_throttle"))["auto_drive"])
                    radial_id = next(engine["id"] for engine in engines if engine["name"] == "Radial Aircraft")
                    self.assertTrue((await control("select_drive_engine", engine_id=radial_id))["propeller"])
                    self.assertEqual((await control("shift_gear", direction="up"))["shift"], "at_end")
                    self.assertEqual((await control("select_drive_engine", engine_id=1))["engine_id"], 1)
                    off = await control("toggle_ignition")
                    self.assertFalse(off["ignition_on"])
                    self.assertFalse(off["running"])
                    self.assertTrue((await control("toggle_ignition"))["ignition_on"])
                    await control("set_automatic_gearbox", enabled=False)
                    idle = await control("advance_drive", seconds=1.5)
                    self.assertEqual(idle, await control("drive_telemetry"))
                    self.assertTrue(idle["running"])
                    await control("set_brake", level=0.85)
                    self.assertEqual((await control("shift_gear", direction="up"))["shift"], "ok")
                    self.assertEqual((await control("advance_drive", seconds=0.5))["gear"], 1)
                    self.assertFalse((await control("advance_drive", seconds=2.0))["shifting"])
                    self.assertTrue((await control("set_drive_recording", enabled=True))["recording"])
                    self.assertEqual((await control("launch_control", stage=True))["brake_target"], 0.85)
                    self.assertTrue((await control("advance_drive", seconds=0.9))["launch"])
                    self.assertEqual((await control("launch_control", stage=False))["brake_target"], 0)
                    release = await control("advance_drive", seconds=1.2)
                    self.assertFalse(release["launch"])
                    self.assertGreater(release["speed_kmh"], 1)
                    self.assertFalse((await control("set_drive_recording", enabled=False))["recording"])
                    stopped = await call("stop_drive", {"drive_id": drive_id})
                    self.assertAlmostEqual(stopped["audio"]["duration_seconds"], 2.1)
                    self.assertTrue(Path(stopped["wav_path"]).is_file())
                    self.assertTrue((await session.call_tool("drive_telemetry", {"drive_id": drive_id})).isError)
                    self.assertEqual(len(list(Path(output).iterdir())), 5)

                    # Capture the next SDK request ID to send an actual MCP cancellation.
                    batch_request_id = session._request_id
                    pending = asyncio.create_task(session.call_tool("render_all_engines", {"seconds": 10}))
                    try:
                        async with asyncio.timeout(5):
                            while not any(Path(output).glob(".render-*")):
                                if pending.done():
                                    self.fail("Long batch finished before the cancellation test could observe staging.")
                                await asyncio.sleep(0.02)
                        await session.send_notification(ClientNotification(CancelledNotification(
                            params=CancelledNotificationParams(requestId=batch_request_id),
                        )))
                        with self.assertRaisesRegex(McpError, "Request cancelled"):
                            await asyncio.wait_for(pending, timeout=5)
                        async with asyncio.timeout(5):
                            while any(Path(output).glob(".render-*")):
                                await asyncio.sleep(0.02)
                            self.assertEqual((await call("status", {}))["engine_count"], len(engines))
                        self.assertEqual(len(list(Path(output).iterdir())), 5)
                    finally:
                        if not pending.done():
                            pending.cancel()


if __name__ == "__main__":
    unittest.main()
