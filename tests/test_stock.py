"""Exercise the plugin against a separate, unmodified upstream executable."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
STOCK = os.getenv("FIRING_ORDER_STOCK_BINARY")


@unittest.skipUnless(STOCK, "Set FIRING_ORDER_STOCK_BINARY to the stock simulator.")
class StockCLI(unittest.IsolatedAsyncioTestCase):
    async def test_stock_stdio(self):
        binary = Path(STOCK).resolve(strict=True)
        rows = subprocess.check_output([str(binary), "--list"], encoding="utf-8").splitlines()
        self.assertGreater(len(rows), 0)
        with tempfile.TemporaryDirectory(prefix="stock outputs ") as folder:
            params = StdioServerParameters(
                command=sys.executable, args=["-B", str(ROOT / "server.py")],
                cwd=folder, env={**os.environ, "FIRING_ORDER_BINARY": str(binary),
                                 "FIRING_ORDER_OUTPUT_DIR": folder, "FIRING_ORDER_ENABLE_SPEAKERS": "0"},
            )
            async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                await client.initialize()
                names = {tool.name for tool in (await client.list_tools()).tools}
                self.assertEqual(names, {"status", "cli_help", "list_engines", "test_engines",
                                         "render_engine", "render_all_engines", "analyze_render"})

                async def call(name, **args):
                    reply = await client.call_tool(name, args)
                    self.assertFalse(reply.isError, reply.content)
                    return reply.structuredContent

                status = await call("status")
                self.assertFalse(status["machine_controls"])
                self.assertFalse(status["speakers_enabled"])
                self.assertFalse((await call("cli_help"))["machine_controls"])
                inventory = (await call("list_engines"))["result"]
                self.assertEqual(status["engine_count"], len(rows))
                self.assertEqual([item["id"] for item in inventory], list(range(1, len(rows) + 1)))
                for name in ("start_drive", "play_engine"):
                    self.assertTrue((await client.call_tool(name, {"engine_id": 1})).isError)
                self.assertEqual(list(Path(folder).iterdir()), [])
                demo = await call("render_engine", engine_id=1, seconds=1, microphone="cabin")
                self.assertGreater(demo["telemetry_rows"], 0)
                self.assertTrue(Path(demo["telemetry_path"]).is_file())
                audio = await call("analyze_render", render_id=demo["render_id"])
                self.assertFalse(audio["silent"])
                self.assertEqual(audio["rms_dbfs"], demo["audio"]["rms_dbfs"])
                batch = await call("render_all_engines", seconds=0.5)
                self.assertEqual([item["engine"] for item in batch["renders"]], inventory)
                report = await call("test_engines")
                self.assertTrue(report["passed"])
                self.assertEqual([item["engine"] for item in report["engines"]], inventory)
