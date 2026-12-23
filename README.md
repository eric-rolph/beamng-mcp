# BeamNG MCP

<!-- mcp-name: io.github.eric-rolph/beamng-mcp -->

Let an AI assistant inspect, drive, test and build for BeamNG, with firm limits on anything that can change your game.

[![CI](https://github.com/eric-rolph/beamng-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/eric-rolph/beamng-mcp/actions/workflows/ci.yml) [![Python 3.11–3.13](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/) [![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/eric-rolph/beamng-mcp/blob/main/LICENSE)

[![A white pickup truck entering the Cannon Wash building in BeamNG](https://raw.githubusercontent.com/eric-rolph/beamng-mcp/main/examples/cannon_car_wash/repository/images/01_exterior.png)](https://youtu.be/9bT0M9PmFts)

*Cannon Car Wash, a playable mod built with this project. [Watch the video](https://youtu.be/9bT0M9PmFts).*

BeamNG MCP is a [Model Context Protocol](https://modelcontextprotocol.io/) server that runs on your own PC. It gives any MCP-capable AI client 75 typed tools for simulations, maps, mods and driving. The AI chooses what to do. It never steers or brakes the car in real time, because a local control loop does that.

> [!WARNING]
> This is alpha software for simulation only. Keep a manual way to stop the car. Never use it to control a real vehicle.

## Choose a setup

| | Your running game | Full control | No game needed |
| --- | --- | --- | --- |
| **Good for** | Looking around, screenshots, performance checks and small changes | Scenarios, sensors, live map edits and self-driving | Building and checking mods and levels |
| **BeamNG version** | Retail BeamNG.drive with the official MCP server, checked on 0.40.5 | BeamNG.tech 0.38. Retail 0.38 is experimental | Any. Test the result in the game |
| **Connects through** | BeamNG's own MCP server | BeamNGpy and this project's Lua bridge | Files in a confined workspace |
| **First tool to call** | `native_status` | `simulator_status` | `mod_scaffold` |

One installation covers all three.

## Quick start on Windows

You need Python 3.11–3.13, [`uv`](https://docs.astral.sh/uv/) and an MCP-capable AI client.

**1. Install and check your PC.** `doctor` looks at your setup without starting BeamNG.

```powershell
git clone https://github.com/eric-rolph/beamng-mcp.git
Set-Location .\beamng-mcp
uv sync --extra dev
uv run beamng-mcp doctor
```

**2. Add the server to your AI client.** Use the full path to your copy. `uv run beamng-mcp client-config` prints this for you.

```json
{
  "mcpServers": {
    "beamng": {
      "command": "C:/absolute/path/to/beamng-mcp/.venv/Scripts/beamng-mcp.exe",
      "args": ["serve", "--transport", "stdio"]
    }
  }
}
```

For Codex or the ChatGPT desktop app, run this instead:

```powershell
codex mcp add beamng -- C:/absolute/path/to/beamng-mcp/.venv/Scripts/beamng-mcp.exe serve --transport stdio
```

Restart the client if the tools don't appear in a chat that was already open.

**3. Connect the game.**

- **Your running game:** turn on **Options > Advanced > Enable MCP server** in BeamNG, then run `uv run beamng-mcp native-check --json`. It only reads from the game. If BeamNG uses a port other than 29292, set `[native_mcp].url` in `beamng-mcp.toml`.
- **Full control:** run `uv run beamng-mcp install-lua` to add the Lua bridge to your BeamNG user folder.

**4. Try a safe first request.**

> Check the BeamNG connection, then describe the current scene. Don't change anything.

[Setup](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/SETUP.md) covers custom game folders, HTTP, Blender, a safe first driving session and troubleshooting.

## What it can do

| Area | What you can ask for |
| --- | --- |
| **Running game** | Read the scene, vehicles, terrain and performance. Take screenshots, move the camera, pause or step physics, spawn or recover a vehicle, change the lighting |
| **Simulation** | Create and run scenarios. Control vehicles, traffic, weather, time and gravity |
| **Sensors** | Camera, lidar, radar, ultrasonic, GPS, IMU, electrics, damage, roads and powertrain |
| **Maps** | Read the road network. Add, change or delete live objects and event triggers |
| **Mods** | Create, edit, check and package a mod in a confined workspace |
| **Soft bodies** | Turn a prepared Blender model into a BeamNG soft-body mod, ready to test in the game |
| **Level checks** | Check terrain, trees, assets and logs. Compare before and after images |
| **Driving** | Use BeamNG's own AI or camera-based lane keeping. `hybrid` mode currently works the same way as `vision-lane` |

The [tool catalog](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/TOOLS.md) lists every tool, resource and prompt.

## Supported versions

This table covers the **full control** setup, tested with BeamNG 0.38 and [BeamNGpy](https://github.com/BeamNG/BeamNGpy) 1.35.1.

| Capability | BeamNG.tech 0.38 | Retail BeamNG.drive 0.38 |
| --- | --- | --- |
| Vehicles, scenarios, traffic, time and environment | Supported | Experimental, depends on the build |
| Cameras | Supported | Needs a Tech license (tested on 0.38.6) |
| Lidar, radar, GPS, IMU and shared memory | Supported | Experimental, depends on the build |
| Lua bridge, telemetry, safety lease and emergency stop | Supported | Experimental, targets 0.38.6 |
| Live map objects | Supported | Experimental |
| Event triggers | Supported | Experimental, live-tested on 0.38.6 |
| BeamNG's own AI driver | Supported | Experimental |
| Vision and hybrid driving | Supported | Needs the Tech camera (tested on 0.38.6) |

Mod building, soft-body building and level saving work the same way on both. Test built content in the game.

**Newer versions:** 0.38 is the tested baseline, not the version installed on the development machine. On November 7, 2026, retail 0.40.5.0.302427 worked through BeamNG's own MCP server. Full control could not connect, because that build lacks `tech_techCore`, which the BeamNGpy connection needs. Don't assume full 0.40 support. See the [comparison with the official server](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/OFFICIAL_MCP_PARITY.md).

## Safety

**Always on**

- The server talks to BeamNG only on your own PC. The optional HTTP mode is also local and needs a secret token. Your AI client may still send what it receives, including screenshots, to its provider.
- No tool runs arbitrary code, opens a shell or reads files outside the allowed folders.
- Self-driving starts only after the game confirms a safety lease. If Python stops responding, the game turns the AI off and brakes. This can't help if BeamNG itself freezes.

**Off until you turn it on**

| To allow this | Set this to `true` | Also needed each time |
| --- | --- | --- |
| Copying a mod into BeamNG, which then runs the mod's Lua code | `workspace.allow_mod_install` | `confirm=true` |
| Changing or deleting objects that came with the level | `workspace.allow_existing_map_object_edits` | `confirm=true` to delete |
| Saving changes to a level | `workspace.allow_persistent_map_edits` | `confirm=true`, the exact level name and an open World Editor |
| Downloading vision model weights | `vision.allow_model_downloads` | Nothing more |

After changing either map setting, run `uv run beamng-mcp install-lua --force` so the game's copy matches. Work on a copy of a level, never on the original game files.

Checks can catch mistakes in a mod, but they don't make it safe to run. Review a mod before you install it. If you use Blender MCP, know that its own connection can run any code in Blender and may record that code. Set `BLENDER_MCP_DISABLE_TELEMETRY=1` before starting it with private work.

Read the [security policy](https://github.com/eric-rolph/beamng-mcp/blob/main/SECURITY.md) before you turn on HTTP or level saving.

## How it works

```mermaid
flowchart TB
  AI["AI client"] -->|"asks for a task"| MCP["BeamNG MCP"]
  MCP --> NATIVE["BeamNG's MCP server<br/>running game"]
  MCP --> PY["BeamNGpy and Lua bridge<br/>full control"]
  MCP --> FILES["Mod workspace<br/>no game needed"]
  MCP -->|"start and stop"| LOOP["Local driving loop<br/>10–30 times a second"]
  LOOP <-->|"camera in, controls out"| PY
  NATIVE --> GAME["BeamNG"]
  PY <--> GAME
```

During self-driving, camera images go straight to the driving loop, not through the AI client. [Architecture](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/ARCHITECTURE.md) explains the parts, trust boundaries and failure behavior.

## Examples

- **[Cannon Car Wash](https://github.com/eric-rolph/beamng-mcp/tree/main/examples/cannon_car_wash):** a drive-through that washes your car, repairs it and fires it out at 100 m/s. It shows the whole route from Blender source to a tested release.
- **[Giant Props](https://github.com/eric-rolph/beamng-mcp/tree/main/examples/giant_props):** 23 oversized contraptions, including a toaster, a flyswatter and a vertical pachinko tower.
- **[RTX 5090 vision settings](https://github.com/eric-rolph/beamng-mcp/blob/main/examples/rtx5090-onnx.toml):** a starting configuration for camera-based driving on a local GPU.

## Find the right guide

| I want to | Read |
| --- | --- |
| Install, configure or fix a problem | [Setup](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/SETUP.md) |
| Look up a tool | [Tool catalog](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/TOOLS.md) |
| Set up self-driving or a GPU | [Autonomy and vision](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/AUTONOMY.md) |
| Build a vehicle or prop from Blender | [Soft-body authoring](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/SOFTBODY_AUTHORING.md) |
| Build roads and terrain | [Level pipeline](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/BEAMNG_LEVEL_PIPELINE.md) |
| Understand the design | [Architecture](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/ARCHITECTURE.md) |
| See what is planned | [Roadmap](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/ROADMAP.md) |

## Development

```powershell
uv sync --extra dev
uv run ruff format --check .
uv run ruff check .
uv run mypy src/beamng_mcp
uv run pytest -q
```

Tests that need BeamNG are opt-in, because CI can't run the game. [Development](https://github.com/eric-rolph/beamng-mcp/blob/main/docs/DEVELOPMENT.md) explains how to run them safely, and [Contributing](https://github.com/eric-rolph/beamng-mcp/blob/main/CONTRIBUTING.md) covers pull requests.

## License and trademarks

The Python and original Lua code is available under the [MIT License](https://github.com/eric-rolph/beamng-mcp/blob/main/LICENSE). BeamNG software has its own terms, and BeamNG.tech may need a separate license.

This is an independent community project, not affiliated with or endorsed by BeamNG GmbH. BeamNG, BeamNG.drive and BeamNG.tech are trademarks of their respective owner. No proprietary game maps, models or other assets are included.
