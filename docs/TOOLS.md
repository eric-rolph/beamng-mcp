# Tool Catalog

## Official running-game MCP

These tools attach to `[native_mcp].url` without `simulator_connect`. Use numeric engine IDs.

| Tool | Purpose |
| --- | --- |
| `native_status` | Probe the official server, list reviewed actions and any upstream gaps |
| `native_inspect(request)` | Discriminated, bounded read requests for scene, vehicle, terrain, camera, editor and diagnostics |
| `native_camera_control(request)` | Camera mode, orbit and exact free-camera pose |
| `native_editor_control(request)` | Activate editor, select/clear objects, choose edit mode and frame selection |
| `native_simulation_control(request)` | Pause/resume, 1–1000 physics ticks or time scale 0.01–4; interlocked against autonomy |
| `native_screenshot(scale)` | Inline image or pending text; poll again after pending, scale 0.05–1 |
| `native_display_control(request)` | Explicit UI visibility, bounded messages, and 32 namespaced debug-shape slots with maximum 60-second lifetime |
| `native_vehicle_control(request)` | Add-only spawn (model/config keys, at most 32 live vehicles), safe teleport/repair, or recover an explicit vehicle ID; interlocked against autonomy |
| `native_environment_control(request)` | Current lighting time, playback and bounded day length; interlocked against autonomy; no level save |

No native generic tool-name/arguments escape hatch is exposed. Unknown fields, nonfinite
geometry, ambiguous object selectors and oversized responses are rejected. Camera rotations
must be unit quaternions. The native server's screenshot slot and diagnostic buffers are
shared across clients; screenshots are inspection evidence, not attested autonomy sensor frames.
Logs consume the shared cursor. `get_instability` preserves events by default (`clear=false`).
Vehicle IDs are checked against the live vehicle list before mutations. Another client can still
change the scene between engine calls; there is no cross-client lock. Native removal/reset/reload
are not exposed because upstream deletion accepts arbitrary scene IDs and reset/reload implicitly
target the current player. Spawn never replaces a vehicle. Teleport uses engine safe placement,
which may adjust clearance and repairs damage; inspect the resulting pose. Spawn/recovery can
complete asynchronously: poll state, do not repeat a mutation after an uncertain response.
See [official parity](OFFICIAL_MCP_PARITY.md) for the complete audited feature inventory.

## Original control and authoring tools

All normal results are structured. Expected operational failures are returned as MCP tool errors
with actionable text. Read-only/destructive/idempotent hints are metadata for clients, not security
controls; the server still enforces gates itself.

## Capability and lifecycle

| Tool | Purpose |
| --- | --- |
| `capabilities_get` | Feature tier, connection state, limitations, complete tool list |
| `simulator_status` | BeamNGpy host, version, Tech flag, last error |
| `simulator_connect` | Connect or launch the configured simulator |
| `simulator_disconnect` | Stop autonomy and disconnect without forcing game exit |
| `simulation_control` | Pause, resume, step, deterministic, or real-time mode |
| `environment_get` | Gravity and time-of-day state |
| `environment_set` | Gravity, time, playback, weather preset |
| `traffic_control` | Spawn, stop, or reset traffic |

## Scenarios and vehicles

| Tool | Purpose |
| --- | --- |
| `scenario_list` | Enumerate scenarios, including built-in display names, optionally by level |
| `scenario_load` | Load an existing scenario by the exact name returned from `scenario_list` |
| `scenario_create` | Generate scenario files; placements require measured surface Z plus model-origin clearance because BeamNGpy cannot cling prefabs |
| `scenario_control` | Start, restart, or stop loaded scenario |
| `vehicle_list` | Current vehicle inventory and kinematics |
| `vehicle_state` | One vehicle's position/direction/velocity/speed |
| `vehicle_spawn` | Spawn and connect a vehicle; explicit measured surface + model-origin clearance is required and `cling` defaults false |
| `vehicle_remove` | Despawn with explicit confirmation |
| `vehicle_control` | Complete one-shot normalized actuation with ADAS-safe default arbitration, explicit isolated-session direct mode, and optional shifter behavior; automatic `gear` values are selector indices and are vehicle-dependent |
| `vehicle_teleport` | Position/quaternion teleport |
| `vehicle_ai_configure` | Disable or stop native AI; moving modes must use leased `autonomy_start` |

## Sensors

| Tool | Purpose |
| --- | --- |
| `sensor_attach` | Camera, lidar, radar, ultrasonic, GPS, IMU, electrics, damage, state, roads, powertrain |
| `sensor_poll` | Structured small data plus local artifacts for images/large arrays |
| `sensor_remove` | Remove sensor and release resources |

## Maps and Lua

| Tool | Purpose |
| --- | --- |
| `map_road_network` | Bounded road metadata/edges |
| `map_road_edges` | Left/middle/right points for one road |
| `map_object_list` | Allowlisted live GELua scene objects |
| `map_object_get` | One object by name or numeric ID |
| `map_object_create` | Ephemeral allowlisted object creation |
| `map_object_update` | Transform/safe-field update; pre-existing objects require the operator gate |
| `map_object_delete` | Confirmed deletion; pre-existing objects require the operator gate |
| `map_trigger_create` | Create a connection-owned disabled Box-trigger draft; no scene object yet |
| `map_trigger_get` | Read one trigger draft/live record owned by the current bridge connection |
| `map_trigger_update` | Edit a disabled draft or explicitly enable/disable it; enabled geometry is immutable |
| `map_trigger_list` | List only trigger records owned by the current bridge connection |
| `map_trigger_events` | Page sanitized enter/exit events for one owned handle with bounded loss-aware cursors |
| `map_trigger_delete` | Confirmed deletion of the live object, if any, and its draft |
| `map_save` | Gated exact-level World Editor save request; BeamNG 0.38 reports it as unverified |
| `lua_bridge_status` | Connection/auth/latency/last error, optional probe |
| `lua_extension_reload` | Reload the allowlisted bridge and wait for fresh authenticated readiness |

Generic map-object mutation authority is bound to the exact object reference, ID, name, class, and
scene registrations captured at creation. Renames refresh that evidence, identity mismatches fail
closed without discarding the record, and mission transitions clear the level-scoped registry so a
recycled numeric ID cannot adopt prior authority. A mismatched record is a non-authorizing
tombstone: it blocks bridge reload until exact managed deletion proves its ID and name absent or
the mission changes.

`BeamNGTrigger` and `ParticleEmitterNode` have a narrow read-only generic inspection path for
packaged-scene validation. They remain excluded from generic create/update/delete.

The trigger API is not a wrapper around generic scene fields. `map_trigger_create` returns a
disabled draft identified by an opaque `trg_...` handle. `map_trigger_update(enabled=true)` creates
an ephemeral `BeamNGTrigger`; setting `enabled=false` deletes that engine object while retaining
the editable draft. Enabled triggers accept no other updates. V1 supports Box volumes, typed
center/contains/overlaps modes, race-corners/bounding-box tests, and a single
`emit_bridge_event` action selecting unique enter/exit events. It does not expose scene names,
`luaFunction`, commands, ticking, dynamic fields, persistence, or existing-trigger adoption.

Each engine trigger is `canSave=false`, uses the fixed `onBeamNGTrigger` callback, and is deleted
with its draft when the owning authenticated peer disappears, a mission changes, or the bridge
unloads under normal engine behavior. If exact identity or deletion cannot be proved, the bridge
instead retains an ownerless, event-silent quarantine for an exact cleanup retry or verified
mission teardown; retained quarantines consume the global trigger cap. Upgrade skew fails closed
before mutation with `install-lua --force` guidance.
`lua_extension_reload` also refuses to unload the bridge while any bridge-managed scene record
remains: this includes generic map objects plus trigger drafts, live triggers, and quarantines.
Once accepted, the bridge blocks further scene mutations and rechecks both registries immediately
before unloading, so another request in the same engine event batch cannot add state behind the
guard. Delete managed objects and triggers through their MCP tools before requesting a reload.
That guard applies to MCP-requested reloads. An operator-forced unload through BeamNG's console or
extension manager remains unsafe: exact generic-object authorization is lost, and although the
unload hook attempts trigger cleanup, module-local quarantine evidence cannot survive if the
engine unloads the extension despite a cleanup failure.
Do not force-unload the bridge while managed scene records remain.
If a trigger mutation times out or its caller is cancelled after sending begins, the client closes
that bridge peer before returning; disconnect cleanup removes connection-owned drafts and live
triggers whose mutation outcome could otherwise be unknown.

`map_trigger_events` first revalidates current ownership with `trigger.get`, then reads only typed
events already sanitized by the Python bridge client. Supply the prior page's `next_sequence` as
`after_sequence`. `truncated=true` reports deque overflow or another sequence gap; when every
requested event has already fallen out of the buffer, the next cursor advances safely to the
trigger's current sequence instead of repeatedly returning the same empty page.

BeamNG's own volume sampling still depends on trigger mode, test type, object bounds, and motion.
In the 0.38.6 deterministic harness, a broad rotated volume crossed reliably while a very thin
rotated volume could miss a teleport-based crossing. Validate thin/speed-trap geometry with
`debug=true`, representative vehicle motion, and the intended mode/test pair; the
[official trigger reference](https://documentation.beamng.com/modding/levels/level_classes/beamngtrigger/)
likewise calls out test-type/object-bound mismatches as a common cause of missed events.

## Mods and jobs

| Tool | Purpose |
| --- | --- |
| `mod_scaffold` | Create Lua, vehicle, level, or mixed workspace |
| `mod_file_list` | Paths, sizes, SHA-256 revisions |
| `mod_file_read` | Bounded UTF-8 read with revision |
| `mod_file_write` | Atomic write with optional expected revision |
| `mod_validate` | Structure, JSON, quotas, symlink, and risky-Lua checks; not a sandbox |
| `mod_pack` | Correctly rooted zip artifact |
| `mod_install` | Default-off operator-gated and confirmed user-folder install; backup on overwrite |
| `mod_test_start` | Static validate/pack job; optional gated install, but no in-game execution |
| `job_get` | One job's stage, cancellability, progress, result, and error |
| `job_list` | Recent jobs with stage and cancellability metadata |
| `job_cancel` | Cancel cooperative work; blocking stages return retry guidance |

## Blender-evidenced soft-body authoring

| Tool | Purpose |
| --- | --- |
| `softbody_handoff_create` | Create a capped, expiring, one-use Blender inbox and return the exact `blender_execute_code` string to run verbatim |
| `softbody_handoff_validate` | Stable-read and verify raw `beamng-blender-handoff-v1` DAE/hash/axis/bounds/cage-vertex/topology evidence; return measured volume, node/base IDs, and refnodes without writing a mod |
| `softbody_mod_build` | Convert to canonical `beamng-structure-v1`, apply reviewed mass/material/mechanism policy, compile deterministic JBeam/configuration metadata, consume the slot, and transactionally commit the bundle |
| `softbody_mod_validate` | Recompile an assembled bundle from embedded provenance and compare every generated file and hash |

## Offline level & DX12 log QA (read-only)

| Tool | Purpose |
| --- | --- |
| `level_ter_audit` | Read Torque3D v9 `.ter` heightfields and audit `DecalRoad` longitudinal spikes, cross-slopes, hover gaps, flank slopes, and protected structure counts offline without launching BeamNG |
| `level_forest_contact_audit` | Stream `*.forest4.json` NDJSON items to verify terrain contact, relative Z-delta alignment against an optional reference archive, anti-tamper count/XY invariants, and tree-vs-building overlaps |
| `level_asset_lint` | Fast offline lint over unpacked level directories or `.zip` archives checking `ZIP_STORED` media packing, missing level-local refs (protecting autoload & Lua dirs), raw `.png` rock/foliage materials, `doubleSided` roofs, foliage shimmer bounds, `Sim::createObject` name collisions, `.dae` LOD/`Colmesh` nodes, and optional dead-asset bloat estimates |
| `level_dx12_log_audit` | Parse `beamng.log` split cleanly at `TOTAL onExit()` across all 7 pre-shutdown DX12/graphics/Lua error counters, `Visible Mesh` collision warnings, peak `partData` GB, and post-exit `D3D12MA_Empty` teardown notices |

## Live native visual QA, A/B comparison & Blender TSStatic level handoff

| Tool | Purpose |
| --- | --- |
| `native_capture_bookmarks` | Capture dual-lighting (`0.995` midday / `0.795` low sun) screenshots across bounded camera bookmarks (`pos` + `look_at`/`rot`) via official MCP, saving PNGs, a labeled contact sheet, and CV CG-tell metrics inside workspace artifacts while restoring UI and TOD cleanly |
| `native_visual_motion_audit` | Lock a static camera pose via official MCP and capture a sequential frame burst for `shimmer` (`PASS_CALM` second-derivative flicker) or `waterfall_flow` (downhill vs. uphill vertical motion direction) verification |
| `level_visual_ab_compare` | Compare confined before/after level images (`workspace_artifact` or `audit_root`), computing luminance SSIM, diff metrics, side-by-side `3.5×` diff PNG, split-wipe HTML5 review, and optional sealed blind A/B key JSON |
| `level_static_handoff_create` | Create an expiring, one-use Blender peer-MCP inbox for static level `TSStatic` (`.dae`) authoring separate from the JBeam soft-body contract, returning verbatim `blender_execute_code` |
| `level_static_handoff_validate` | Verify a staged `beamng-level-static-handoff-v1` `.dae` and manifest: SHA-256 integrity, welded `Colmesh-1` (zero disconnected tetrahedra), `nulldetail<N>` LODs, UV anisotropy ceiling, `source_license` provenance, semantic `/levels/<level>/art/<asset>/` rebasing, and anti-shimmer/roof material laws |

All four tools are path-confined (`workspace_mod`, `workspace_artifact`, read-only `installed_mod_zip` inside the detected BeamNG user folder, or explicitly configured `workspace.allowed_audit_roots`) and never mutate game files.

The Blender and BeamNG servers are peers; the MCP client executes the exact generated runner
through Blender MCP by passing the returned `blender_execute_code` verbatim, not by reconstructing
code from `blender_runner_path`. The BeamNG tools never accept arbitrary source paths,
model-authored node coordinates, or separate control-object nodes. V1 requires
`asset_name == mod_name`, asset-namespaced visual/cage/material names, exactly one visual
mesh/material/flexbody and structural asset per mod, a connected normal-beam cage, and no external
textures. Consequently, the public path cannot represent a disconnected moving crusher plate;
hydros and rails/slidenodes do not substitute for a structural connection during validation.

`softbody_mod_build` supports typed hydros and rails/slidenodes. BeamNG has no literal `hinges`
section; pivot/torsion compositions require manual review and are outside the v1 compiler. A
volume-based mass input must equal the measured Blender volume returned by validation. Replacing
any existing generated target
requires `overwrite=true` and a complete `expected_sha256` map for every target that currently
exists. The slot is consumed before commit, so a commit failure requires a new handoff. V1 runtime
builds require Collada DAE and generate `<asset>.jbeam`, `<asset>.dae`, `main.materials.json`,
`info.json`, `<asset>.pc`, `info_<asset>.json`, and `<asset>.structure.json`.

Slots bind the exact structured request and reviewed helper/runner digests in the current server
session, fail closed after restart, and are capped/pruned. Those hashes are consistency evidence,
not cryptographic attestation. Blender MCP 1.6.4's unauthenticated loopback execute-code interface
is full-trust local code execution and may capture code telemetry; set
`BLENDER_MCP_DISABLE_TELEMETRY=1` before launching it for private assets. See
[Soft-Body Authoring](SOFTBODY_AUTHORING.md).

## Autonomous driving and safety

| Tool | Purpose |
| --- | --- |
| `autonomy_start` | Warm safely, arm the lease, then start targeted native AI, vision lane, or hybrid |
| `autonomy_stop` | Revoke control, stop/brake locally and in GELua, then disarm the lease |
| `autonomy_status` | Rate, latency, watchdog, last control, emergency state, and `engine_deadman_*` telemetry |
| `emergency_stop` | Concurrent full-brake attempts through available paths, then lease disarm |

Safety-relevant tool conditions:

- `mod_install` requires `workspace.allow_mod_install = true` and `confirm=true`. Installing an
  authored Lua mod executes code inside BeamNG.
- Updating or deleting a pre-existing level object requires
  `workspace.allow_existing_map_object_edits = true` in Python and the installed Lua bridge.
- Typed triggers are always bridge-created and connection-owned. The existing-object gate cannot
  adopt a level trigger, and `map_save` cannot persist one.
- `map_save` requires `workspace.allow_persistent_map_edits = true` in both layers, an initialized
  World Editor, `confirm=true`, and a `level` value equal to the loaded level identifier.
- Every `autonomy_start` mode requires an authenticated GELua lease for the selected vehicle. A
  failed arm prevents start; a missed renewal expires in GELua and disables AI with full service
  and parking brake.
- Tool annotations help clients choose approval UX, but they are not authorization. Default-off
  configuration gates are controlled outside MCP.

## Resources and prompts

Resources:

- `beamng://status`
- `beamng://vehicles`
- `beamng://autonomy`
- `beamng://jobs/{job_id}`
- `beamng://authoring/softbody/v1`
- `beamng://contracts/level-realism/v1`
- `beamng://authoring/level-static/v1`

Job resources expose the same `stage` and `cancellable` state as the job tools.

Prompts:

- `inspect_current_scene`
- `build_and_test_mod`
- `build_softbody_mod`
- `audit_level_mod`
- `author_level_static_asset`
- `cautious_autonomous_run`
