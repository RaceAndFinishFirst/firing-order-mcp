# Firing Order MCP

<!-- mcp-name: io.github.RaceAndFinishFirst/firing-order-mcp -->

A standalone, unofficial [Model Context Protocol](https://modelcontextprotocol.io/)
server for [Meenic's Firing Order](https://github.com/Meenic/firing-order).
Use a local MCP client to explore engines, generate WAVs and inspect telemetry.
The Python plugin launches a separately installed simulator over local pipes.

## Choose an executable

| External simulator | Tools discovered on startup |
|---|---|
| [Stock Firing Order at 5a431e8](https://github.com/Meenic/firing-order/commit/5a431e8bf96b47bdd4cb2b8a9c81c29f141c96ba) | **7** – status, help, engine inventory, single and batch rendering, analysis and self-test |
| [Protocol 3 build at 0092bc6](https://github.com/RaceAndFinishFirst/firing-order/commit/0092bc66e5548afeeb2e9899232a355c6de4aded) | **27** – the seven above plus scripted driving, 18 interactive session tools and opt-in speaker playback |

Start with stock for rendering. The extra tools require C++ changes from
[closed PR #9](https://github.com/Meenic/firing-order/pull/9). That build is
unofficial. The stock simulator provides keyboard controls in a terminal,
but its CLI lacks the command pipe, snapshots and bounded speaker demo.
Installing the Python package alone cannot add those features.
The plugin selects the extended tools only when `--machine-version` returns
`3`. Both tested builds report the same application version. Re-launch the
server after changing executables. Other revisions may use different CLI formats.

### Build the simulator separately

Use Git, CMake 3.15+ and a C++17 compiler (MSVC on Windows, GCC on Linux,
Apple Clang on macOS). In a parent directory outside this repository,
choose **one** source checkout below. Use a fresh directory named
`fo-engine`. If you already have the desired executable, skip to setup.

**Stock**

```sh
git clone https://github.com/Meenic/firing-order.git fo-engine
git -C fo-engine switch --detach 5a431e8bf96b47bdd4cb2b8a9c81c29f141c96ba
```

**Protocol 3**

```sh
git clone --no-checkout --single-branch --branch feat/mcp-integration https://github.com/RaceAndFinishFirst/firing-order.git fo-engine
git -C fo-engine switch --detach 0092bc66e5548afeeb2e9899232a355c6de4aded
```

The fork branch supplies the source. The full commit ID pins the reviewed
revision independently of the closed PR. Stop if checkout fails or HEAD
differs from the selected ID. The fork's default branch may lack protocol 3.
Use the external checkout only to build the simulator. Run this repository's
`server.py` for the plugin.

**Build either checkout** from its parent directory. Confirm the revision
matches your selection before building.

```sh
git -C fo-engine rev-parse HEAD
cmake -S fo-engine -B fo-engine/build -DCMAKE_BUILD_TYPE=Release
cmake --build fo-engine/build --config Release
cmake -E chdir fo-engine/build ctest -C Release --output-on-failure
```

For Visual Studio use `fo-engine\build\Release\firing-order.exe`.
For Linux and macOS single-configuration generators use
`fo-engine/build/firing-order`. Run the executable with `--list` to verify
the inventory. For the extended build also check `--machine-version`.

## Connect a local MCP client

### Packaged server (0.1.1)

Install with `python -m pip install firing-order-mcp==0.1.1`
in a dedicated virtual environment. Set the client command to the absolute
path of `Scripts/firing-order-mcp.exe` (Windows) or `bin/firing-order-mcp`
(Linux/macOS) inside that environment. Omit the script argument and keep
the environment settings in the example below. A registry client using
`uvx` also needs the separate simulator and `FIRING_ORDER_BINARY`.
For crash recovery use `python -m firing_order_mcp.recover_drive` in the
installed environment with the same two paths shown below.

### Source checkout

From this plugin directory, create a Python 3.11 or 3.12 virtual environment.
The SDK version used in Windows testing was 1.30.0.

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**Linux or macOS**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Add this entry to a client that launches a local stdio server. Replace all
paths with absolute paths on the client computer. Use a trusted executable
and a private, writable output directory.

```json
{
  "mcpServers": {
    "firing-order": {
      "command": "C:\\path\\to\\firing-order-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\firing-order-mcp\\server.py"],
      "env": {
        "FIRING_ORDER_BINARY": "C:\\path\\to\\fo-engine\\build\\Release\\firing-order.exe",
        "FIRING_ORDER_OUTPUT_DIR": "C:\\path\\to\\renders"
      }
    }
  }
}
```

On Linux and macOS, set `command` to the full path of `.venv/bin/python`
and use absolute POSIX paths for the script, simulator and output folder.
Output defaults to `~/FiringOrderMCP/renders`. Set
`FIRING_ORDER_ENABLE_SPEAKERS=1` only if local audible playback is desired
with protocol 3. The operator controls these settings.

Ask your client to call `status` and `list_engines`, then render engine 1
for five seconds with telemetry. Check `machine_controls` before requesting
a session. Files are written on the server computer.

## CLI coverage

The adapter discovers the current engine IDs and descriptions from the
executable. The original CLI formats and terminal keyboard handling are
preserved.

| Firing Order feature | MCP tool | Result |
|---|---|---|
| `--version` | `status` | Version, engine count, output location, machine protocol and speaker configuration |
| `--list` | `list_engines` | Engine IDs, names and descriptions |
| `--help`, `-h` | `cli_help` | Native usage, trace syntax and machine protocol availability |
| `--render`, `--trace` | `render_engine` | Auto-drive demo WAV, peak RPM and kW, PCM metrics and optional trace CSV |
| `--render-all` | `render_all_engines` | One outside-mic WAV and metrics per engine in a new batch directory |
| `--test` | `test_engines` | Per-engine and overall pass/fail results from the native self-test |
| Local WAV inspection | `analyze_render` | Duration, format, peak and RMS dBFS, silence and full-scale sample count for a single render or recorded drive |
| Native speaker output (protocol 3) | `play_engine` | Audible auto-drive demo on the default device, with a completion response |

`render_engine` accepts 0.5–60 seconds and defaults to 10 seconds.
`render_all_engines` accepts 0.5–10 seconds per engine and defaults to 3 seconds.
The CLI's own duration limit is 3,600 seconds. MCP uses shorter limits to bound
CPU time and per-call disk use. The native render writes 256-frame blocks and
can round the WAV duration up to the next block. Trace data is sampled about
10 times per second, with simulated RPM, gear, speed, throttle, manifold
pressure ratio, boost in bar (the `boost` column) and power in kW. PCM metrics
are unweighted.

Speaker playback synthesizes audio in real time through waveOut on Windows,
Audio Queue on macOS, or ALSA on Linux. It requires an available default audio
device and should be called only when the user asks for audible playback. It
runs for 0.5–15 seconds (default 5) with volume 0.001–0.5 (default 0.25) and
returns after the demo. It creates no WAV. Speaker playback uses auto-drive.
For live manual control while listening, use the terminal dashboard.

## Terminal dashboard coverage (protocol 3)

For an interactive sequence of MCP calls, use `start_drive` and keep its
`drive_id`. The tools below apply controls to that same simulator process.
`advance_drive` runs 0.01–5 seconds of simulation and returns fresh telemetry.
Time advances only when called, so you can read a gauge and decide what to do
next before moving the car farther. `stop_drive` closes the process and
returns a WAV if any simulated frames were recorded.

| Dashboard feature | Session tool |
|---|---|
| Start or switch engine (left/right, N/P) | `start_drive`, `select_drive_engine` |
| W/up and throttle hold 0–9 | `set_throttle`. Use the digit divided by 9 for a preset, or zero to release. |
| S/down | `set_brake` |
| V | `set_clutch`. Zero releases the clutch pedal. |
| Space | `blip_throttle` |
| X/Z | `shift_gear` |
| G | `set_automatic_gearbox` |
| T | `set_traction_control` |
| A | `set_auto_drive` |
| E | `toggle_ignition`. A new drive has ignition on. Check `ignition_on` for the switch and `running` for whether the engine has caught. |
| C | `set_microphone` |
| Plus, equals, minus | `set_volume` |
| R | `set_drive_recording`. Pause and resume within one WAV. |
| Launch control | `launch_control`. Stage in first gear with a compatible engine running near a stop, advance until telemetry shows `launch: true`, then release and advance again. You can also hold both pedals with `set_throttle` and `set_brake` before advancing. |
| Gauges and g-meter | `drive_telemetry` reads current state and targets. `advance_drive` simulates time and reports the updated readings. |
| Q and Ctrl+C | `stop_drive` finalizes the recording and reaps the simulator process. |

One drive can be open per server. It can advance up to 60 simulated seconds
and accept up to 300 control operations. It expires after 60 seconds without
a drive call or five minutes total. Expiry and server shutdown discard
unpublished audio from a still-running simulator. If the simulator has
already crashed, cleanup retains its recording and logs the path. The same
applies if closing the simulator fails. Finish a recording with `stop_drive` to publish its WAV. If the
adapter saves the WAV but cannot remove its staging directory, it returns the
WAV path and logs the cleanup error on stderr. A reader that blocks renaming
can leave a duplicate in the staging folder. If a lock prevents reading or
publication fails, the drive closes and the error gives the retained original
WAV path. Release the lock and copy the WAV from that path. The server keeps
the file across restarts. Check the recovered audio before deleting the folder.

### Recovering partial crash audio

A native crash can leave a `drive.wav` that appears to be zero seconds long.
The simulator updates the WAV header when it closes normally. Once the
simulator has exited, copy the retained file from the logged path to a
private folder. From the repository root, run the following command with
the path of that copy and a new destination filename.

```sh
python recover_drive.py "path/to/drive.wav" "path/to/partial.wav"
```

This local utility accepts only the simulator's unfinished 44-byte header
and up to 60 seconds of 48 kHz stereo 16-bit PCM. It writes a fresh WAV
containing the complete frames available on disk and refuses to overwrite
any file. The result is partial. Buffered samples lost at the crash cannot
be recovered. A WAV with a finalized header can be inspected directly.
Keep the original until you have verified the copy.

### Scripted drives

`drive_engine` runs one headless simulation with an initial engine ID and
1–100 timed steps. Each step advances 0.01–60 seconds, with a 60-second limit
for the whole drive. Each call starts with the ignition on, neutral gear,
traction control on, manual gearbox, outside microphone and volume 0.8.
Pedals and switches persist between steps. Engine changes reset the engine,
pedals, blip and auto-driver phase. One-shot actions apply at the beginning
of a step. The simulator advances in sample frames and reports telemetry at
each step end.

| Dashboard feature | `drive_engine` step or result |
|---|---|
| Left/right, N/P | Select any available `engine_id` |
| W/up and S/down | Set `throttle` and `brake` from 0 to 1, including both simultaneously. Use 0 to release a pedal. |
| Throttle hold 0–9 | Set `throttle` to the digit divided by 9. The target holds until changed. |
| V | Set `clutch` from 0 (released) to 1 (fully pressed). |
| Space | Set `blip: true` for a 0.22-second blip. |
| X/Z | Set `shift` to `up` or `down`. Telemetry reports `ok`, `at_end`, or `too_fast`. |
| G, T, A | Set `automatic`, `traction`, or `auto_drive`. A pedal update or blip takes over from auto-drive unless the same step explicitly re-enables it. |
| E | Set `toggle_ignition: true` to switch the ignition once. Read `ignition_on` to see its state before or after cranking. |
| C | Select `outside`, `engine_bay`, or `cabin` with `microphone`. |
| Plus, equals, minus | Set `volume` from 0 to 1.5. |
| R | Set `record: true` to record and `record: false` to pause. Active segments are joined in one WAV and returned with its analysis ID. |
| Launch control | Shift into first on a supported engine, apply throttle and brake together, then release the brake. Telemetry includes the `launch` flag. |
| Gauges and indicators | Read telemetry for RPM, gear, speed, pedal state, power, torque, manifold pressure, boost, slip and acceleration in g. Flags cover engine running, limiter, shift recommendation, shifting, propeller, clutch slip, traction and launch. |
| Q and Ctrl+C | A scripted drive exits automatically when its final step completes. |

For example, start a Muscle V8 (engine 1), prepare a launch and record just
the launch and release:

```json
{
  "engine_id": 1,
  "steps": [
    {"seconds": 1.5},
    {"seconds": 0.5, "shift": "up", "brake": 0.85},
    {"seconds": 0.9, "throttle": 1, "record": true},
    {"seconds": 1.2, "brake": 0}
  ]
}
```

Both driving modes work without an audio device. They return simulated readings
and can write a WAV. Terminal drawing, keyboard repeat, interactive audio
crossfades on engine changes, and attachment to an already-running dashboard
remain terminal features. Engine editing and fixed-RPM control are outside the
upstream application.

## Native machine interface

The following interface belongs to the external protocol 3 simulator.
`--machine-version` prints `3` for this protocol. The adapter checks the
protocol version before launching a drive and validates the telemetry fields
before returning a tool result. The regular CLI help remains stable.

`--control` reads ASCII commands on stdin, one per line. The commands are:

```text
engine <1-based ID>
pedals <throttle 0..1> <brake 0..1> <clutch 0..1>
throttle <0..1>
brake <0..1>
clutch <0..1>
blip
shift <-1 or 1>
ignition
automatic <0 or 1>
traction <0 or 1>
auto_drive <0 or 1>
mic <0 outside | 1 engine bay | 2 cabin>
volume <0..1.5>
record <0 or 1>
advance <positive number of 48 kHz frames>
snapshot
quit
```

Each `advance` and `snapshot` writes one JSON line with cumulative frame count,
current telemetry, and control targets. Decimal arguments use a period.
Invalid commands exit nonzero with the input line number. EOF or `quit`
closes any recording. Use one of those to stop an idle direct pipe invocation. Recording writes
`drive.wav` in the process working directory and requires that name to be
free. Use a fresh directory for direct invocations. The process caps total
advance at 2,880,000 frames and accepts at most 1,202 commands.

`--play <id> <seconds> <mic> <volume>` runs the native speaker demo to completion
or reports a device error. Its arguments follow the same limits as the MCP tool.

The adapter invokes a trusted, operator-configured executable with fixed
argument arrays. Drive sessions have a separate worker slot so a render or
self-test can run alongside drive controls and stop requests. Each group
serializes its own calls. The idle and total lifetime limits still apply.
Calls have process
timeouts. The adapter kills and reaps a simulator when it receives cancellation
during a render, playback, self-test, or drive exchange. Cancelling a drive
exchange closes that drive and discards any staged recording. Once
`stop_drive` starts finalizing a recording, it finishes the save. WAVs and CSVs are
staged in private per-call directories and published together after checks.
For permission and sharing errors during WAV validation, drive copying and
publication, the adapter retries four times over 0.75 seconds per operation.
If a save still fails, the error and server stderr identify the retained
recording or render directory. Copy the files after releasing the lock.
A simulator crash can leave partial audio or an unfinished WAV header.
Cancelling a stop request lets the save finish. Check server logs for its
saved or recovery path when the client has already cancelled.
Other failed operations attempt to remove temporary files. An abrupt shutdown
can leave staging files. Completed files remain until the operator
deletes them. Keep the output directory writable only by trusted users.

### Cancellation and SDK 1.30.0

A cancellation delivered while `start_drive` creates the simulator rolls
back that creation before the next drive operation. A separate race remains
in the SDK when a cancellation and a reply cross on stdio. The connection can
close even during a telemetry read. Reconnect and verify saved output before
repeating any operation with side effects. The adapter cannot confirm delivery
of a drive ID once the SDK takes over sending the response.

To reproduce in an isolated Windows test process with SDK 1.30.0, initialize
stdio, start a drive, then issue successive `tools/call` requests for
`drive_telemetry` using that drive ID. For request IDs 2 through 609,
send `notifications/cancelled` with the same request ID after
`(id % 15) * 50` microseconds, before reading the reply. Wait for that ID's
response before the next request. Timing varies. The probe can end in EOF
and an SDK stream error. The same probe also failed on a minimal FastMCP
server with a single worker-thread tool. The adapter uses a cancellation
checkpoint after worker completion. FastMCP owns the final response and
offers no tool-level hook to arbitrate this race.

`analyze_render` retries temporary read locks four times over 0.75 seconds.
For a persistent lock, close the reader and retry with the same render ID.

## Testing and platform evidence

Run from this directory with the plugin environment's Python. For the
complete suite set `FIRING_ORDER_STOCK_BINARY` to the absolute stock binary
path and `FIRING_ORDER_BINARY` to the protocol 3 binary path.
These test variables let the suite exercise both modes independently.
For a stock-only check set the stock variable and use the second command.

```sh
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p test_stock.py -v
```

The tests launch isolated stdio clients. The stock test covers every stock
tool, discovery and rejection of extended calls. The protocol 3 suite covers
sessions, real process cleanup, cancellation, rendering and recovery.
Some tests require Windows file sharing. The suite keeps speaker output off.

The predecessor integration passed automated checks on Windows, Linux
(Python 3.11 and 3.12) and Apple Silicon macOS. Its 20 engines passed native
self-tests and six-second audio parity comparisons. Windows desktop-client
operation and quiet but audible playback were confirmed with that integration.

### Compatibility recheck (2026-12-24 UTC)

The read-only check found the upstream, protocol 3 and plugin refs and the
published 0.1.1 artifacts unchanged. No tests were rerun.

Earlier Windows tests passed all seven stock tools on both upstream source
builds. Only [main at 5a431e8](https://github.com/Meenic/firing-order/commit/5a431e8bf96b47bdd4cb2b8a9c81c29f141c96ba)
had the 1.9 TDI (engine 20), which passed rendering and analysis.
[v1.1.1 at 622b846](https://github.com/Meenic/firing-order/commit/622b846b9e3e410847e0b8aa8018cb1798b86d5c)
had 19 engines. Its targeted check used engine 19 (Fart Engine).

The standalone suite passed 27/27. The locally installed 0.1.1 wheel passed
discovery and TDI rendering and analysis with stock main and the separate
unofficial protocol 3 build. Only protocol 3 exposed all 27 tools and ran
the drive lifecycle check. The SDK 1.30.0 cancellation race described above
can disconnect a client and lose an open drive.

### Windows Codex client check (2026-12-24 UTC)

The installed Codex CLI app-server backend (`0.180.0-alpha.5.1`) started
an ephemeral thread, but the sandbox blocked both MCP server launches.
On retry with local process access and a temporary configuration, Codex
launched the plugin installed from the locally built Windows 0.1.1 wheel.
All ten files inside that wheel matched the PyPI wheel byte for byte.
Only the ZIP creator-platform fields differed.

Codex discovered 7 tools on stock main (`5a431e8`) and 27 on the separately
built unofficial protocol 3 executable. Twelve non-playback calls succeeded.
Each mode ran `status`, `list_engines`, `render_engine` and `analyze_render`.
For the one-second 1.9 TDI cabin render, the WAVs and telemetry CSVs were
byte-identical across modes. Both analyses reported -22.80 dBFS RMS.
Protocol 3 also ran `start_drive`, `advance_drive`, `drive_telemetry` and
`stop_drive`.

A thirteenth call, `play_engine` on protocol 3, reported completion.

In a separate listener check, the Codex CLI app-server used plugin 0.1.1
and the separately built unofficial protocol 3 executable to play the
1.9 TDI once for 2 seconds at plugin volume 0.15. `play_engine` returned
`completed: true`. The live Windows output meter peaked at 0.0389, and
the listener reported "heard". This confirms audible playback only on
the tested Windows setup with Razer Leviathan V2 X speakers.

These checks did not exercise every tool, graphical chat, natural-language
tool selection or the known SDK 1.30.0 cancellation race. Playback on other
devices remains unverified.

Official simulator downloads remain untested. Linux and macOS installed-wheel
operation, desktop-client use and audible playback remain unverified, as
does Intel Mac execution.
Linux playback requires an ALSA runtime and a working default device.

## Credits and license

Independent plugin maintained by RaceAndFinishFirst. Firing Order and its
procedural engine are by Meenic. The adapter originated in the MIT-licensed
Firing Order integration proposal. See [LICENSE](https://github.com/RaceAndFinishFirst/firing-order-mcp/blob/main/LICENSE) for the MIT terms
and attribution. Obtain the simulator separately under its
[upstream license](https://github.com/Meenic/firing-order/blob/main/LICENSE).
