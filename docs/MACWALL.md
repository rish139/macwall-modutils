# MACWALL — MacWall Gateway and the MACWALL-TUI console

**MacWall Gateway is the macOS compatibility gateway for Windows-authored mods on the Epic 2.5
build of Cyberpunk 2077.** It exists so that adding a mod to this install is a **data + guard**
operation, not a new fork of the mod or of the frameworks. This file is the reference for both
parts of MacWall:

- **MacWall Gateway** — the RED4ext plugin `red4ext/plugins/macwall_gateway/macwall_gateway.dylib`
  (`porting/macwall_gateway/`): a native guard host, an inter-plugin broker and the host of the
  macOS-only crash repairs.
- **MACWALL-TUI** — the terminal console (`tui/`, binary `macwall-tui`): a front end that both
  displays and drives the manifest (`mods.yaml`, or the optional gitignored
  `private/mods.full.yaml` when present), the address DB, the boot verdicts and the
  admission/removal/Nexus tools.

Naming note: the console app is **MACWALL-TUI**. The plugin remains **MacWall Gateway**. MACWALL is
the project title; the console does not rename the plugin.

Windows mods stay as shipped (`.reds`, `.archive`/`.xl`, YAML, CET Lua). MacWall supplies only the
adapters, native guards and declared compatibility fixes that macOS needs.

## The four jobs

| Job | What it does | Where |
|---|---|---|
| **1. Native guard host** | Owns macOS-only crash repairs as modular guards (guard #1–#3, below). A new crash becomes one guard: RVA + ABI + predicate. Guards are gated by the game Mach-O UUID (`C2BDBD51…`) and configurable via `macwall.ini`. | `porting/macwall_gateway/src/Main.cpp` |
| **2. Inter-plugin broker** | Chains a hook another plugin owns and routes the data to the plugin that needs it. Current use: Codeware owns `CScriptedDataEnvironment::~`; MacWall chains onto Codeware's cooperative chain and calls Mod Settings' `modsettings_process_script_data`. This is the seam for plugins not written to cooperate on macOS. | `Main.cpp` (`BrokerScriptDataDtor`) |
| **3. Compatibility rule engine** | One evidence-gated mechanism, applied to **all matching mods** and backfilled to existing ones. No per-mod code. Examples: `$props: AutoFlats` + `TweakDBID(...)` for RTTI-less TweakDB flats, `.xl` pairing, input-fragment merge. | `data/compat_rules.json`, `tools/macwall_rules.py`, `tools/macwall_reconcile.py` |
| **4. Admission gateway** | Takes any Windows mod zip through one gated pipeline: path translation (`archive/pc/mod → archive/Mac/mod`, CET Lua → plugin mods), atomic staging, rules, `tweak_lint`, input merge, `scc`, `preflight`, snapshot, boot, verbatim report. | `mods.yaml`, `tools/macwall_admit.py` |

## MacWall Gateway (plugin)

The plugin is a minimal RED4ext v1 host (`Main`, `Query`, `Supports`; no SDK address table, no
hidden vault symbols): it uses only the loader's v1 hooking API and a registry of raw game RVAs.
Before attaching anything it reads the game image's `LC_UUID` and refuses to attach any guard when
the UUID is not the expected Epic 2.5.0 build (`C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`) — a
raw-RVA guard can never land on an unexpected build. Plugin version: **1.5.1**.

### Guards

All three guards are registered as `{name, rva, detour, original, enabled}` entries and share the
same detour ABI shape, `void (void*, void*)`.

| # | name | target | purpose |
|---|---|---|---|
| 1 | `layerproxy-cleanup` | `1:0x4c7829c` | Wardrobe-exit crash: the ink teardown helper releases two independent weak-handle pairs. |
| 2 | `attach-controller-lock` | `1:0x4c68084` (`Raw::inkLayer::RegisterListener`, hash 4792499) | Cross-thread ink byte-lock deadlock → bounded acquire, skip the attach and log. |
| 3 | `layerproxy-dispatch` | `1:0x4c77f04` | Event dispatch to the same two LayerProxy weak-handle pairs; stale pairs are redirected or dropped instead of crashing. |

**Guard #1 `layerproxy-cleanup` — the wardrobe-exit fix.** The helper releases two independent
16-byte weak-handle pairs: pair A `{+0x38 ptr, +0x40 control}` and pair B `{+0x48 ptr, +0x50
control}`. The real ABI takes two arguments (`x0` = layer proxy, `x1` = handle); a one-argument
detour clobbers `x1` and SIGBUSes at startup. Each pair is validated separately (`PairSound`: a
null control is sound and skipped by the original itself; a control or target that is tiny,
misaligned or unreadable is unsound), so one stale pair never skips the other pair's valid
deregistration. Both sound → call the original. One sound → call the original on a stack shim
(0x58 B) carrying only the sound pair. Both unsound → skip. Skipping the whole helper leaves no
lock held and no refcount unbalanced: a skip is a listener-registration leak, not a deadlock. The
detour therefore fixes the crash for every mod that reaches this path.

**Guard #2 `attach-controller-lock` — deadlock → skip + log.** `1:0x4c68084` takes the ink
layer's byte spinlock at `x0+0x108` as its first action. The observed freeze was cross-thread: the
main thread in `JobHandle_Wait` waiting for a job worker that spun forever on that lock. The game
takes the lock as `0x80` and releases it with `ldclralb` clearing bit 7 only when the byte is
exactly `0x80`. The detour:

- validates `x0` and the lock byte (`ProbeReadable`; a garbage pointer is a skip, not a fault);
- skips instantly when the byte is neither `0` nor `0x80` — a dead lock that can never be released
  or acquired (observed in the wild: `0xb0`);
- otherwise acquires the byte with a bounded budget (default 500 ms, `attach_timeout_ms`), released
  before calling the original so the original's own acquire is uncontended; on timeout the attach
  is skipped (the original returns void and both callers ignore `x0` afterwards), and the job
  completes;
- logs rate-limited (first 8 skips, then every 64th) through the plugin logger and on stdout.

**Latest evidence (2026-12-19 audit):** the hook is installed at `1:0x4c68084` but
`red4ext/logs/hookstats.json` reports 0 hits and all 12 recorded launch logs report
`attach_hits=0 attach_timeouts=0` (including a 2878 s session with 26123 cleanup and 17156
dispatch hits). The function body matches the derivation (lock `+0x108`, listener list `+0xA8`),
so this is an **open item**: either the deadlock path was not exercised in those sessions or the
hook sits on an unexecuted path; verify on a TWR-tab repro before treating the guard as cover.
The final audit boot (`framework_audit_final`, 2026-12-19) confirms the `[mw]` mirror on stdout (load, config, three attach lines, watchdog/alive) and still shows `attach_hits=0` with `dispatch_hits=6` over the 42 s run.

**Guard #3 `layerproxy-dispatch`.** Same pair validation for the unguarded dispatch sibling
reached from `inkLogicController::QueueEvent`. Both pairs sound → call the original untouched (the
hot path). One pair stale → run the original on a stack copy with the stale pair zeroed so it
delivers to the sound one. Both stale → if the object is not a proxy at all but is exactly a layer
class the proxy forwards to (its vtable is a known pair-A or pair-B target), deliver the event to
it directly through the same connector (`1:0x4c6da9c` for pair A, `1:0x4c68064` for pair B); else
drop the event. `dispatch_redirect = off` in `macwall.ini` restores plain dropping. A guard that
drops events is containment, not a fix: Virtual Atelier stayed blank until the root cause (a wrong
`AttachWidgetTree` clone in the address DB, see `docs/RE_NOTES.md`) was corrected; skips then fell
to zero.

A retired fourth guard (`controller-dispatch`, a read-only dispatch census) was diagnostic only
and was removed once the investigation closed.

### Inter-plugin broker: the script-data destructor

`CScriptedDataEnvironment::~` (hash `3993832650`, `1:0x1a51374`) is owned by Codeware through its
cooperative hook chain, so a direct hook from another plugin is bypassed. The gateway therefore
chains onto the hook owner instead:

1. A detached thread waits up to 5 s (5 ms polls) for a peer symbol:
   `codeware_mac_hook_chain_attach`, then `archivexl_mac_hook_chain_attach`.
2. It attaches `ScriptDataDtorDetour` to the destructor's address through that chain (exactly
   once — a second successful chain cannot overwrite the original with a pointer back into this
   plugin).
3. The detour calls `modsettings_process_script_data(void*)` — resolved late with
   `dlsym(RTLD_DEFAULT, …)` in case Mod Settings was not loaded yet — swallows its exceptions,
   and **always forwards** to the chain original so the game's own destructor still runs.
4. No peer symbol → it fails closed and logs exactly why (`Codeware is required for Mod
   Settings`).

Mod Settings' own macOS destructor hook is Windows-only (`porting/modsettings/README.md`);
re-enabling it would process the environment twice.

### Process-state helpers: no-nap and the watchdog

- **App Nap prevention:** one process-lifetime `NSProcessInfo` activity
  (`NSActivityUserInitiatedAllowingIdleSystemSleep`) started at load, so a backgrounded game is
  not throttled into silence. Disable with `disable = no-nap`.
- **Watchdog:** a detached thread prints one `[mw] alive …` line to stdout every 5 s:
  `t=` seconds, guard #1 `hits`/`skips`/`partial`, `last_hit_ago_ms`/`last_skip_ago_ms`,
  `frontmost=<0|1>` (from `NSRunningApplication.isActive`), guard #2 `attach_hits`/`attach_timeouts`,
  guard #3 `dispatch_hits`/`dispatch_skips`/`dispatch_redirects`. `frontmost=0` is what
  distinguishes a real hang from a backgrounded, throttled game: never diagnose a freeze from a
  sample taken while unfocused.

### `macwall.ini`

Optional; read from the plugin directory (next to the dylib) at load. `#` starts a comment;
blank or absent file leaves every guard enabled. Keys are case-insensitive.

| key | values | effect |
|---|---|---|
| `enabled` | `false`/`0`/`no`/`off` | disables all guards (every guard becomes a pass-through). |
| `disable` | `<guard-name>` | disables one guard: `layerproxy-cleanup`, `attach-controller-lock`, `layerproxy-dispatch`. |
| `disable` | `no-nap` | opts out of the App Nap prevention activity. |
| `dispatch_redirect` | `false`/`0`/`no`/`off` | guard #3 drops stale-pair events instead of redirecting them to the layer target. |
| `attach_timeout_ms` | integer 0–60000 | guard #2's lock-acquire budget in ms (default 500). `0` does not hook guard #2 at all (always calls the original); unparsable values keep the 500 ms default and are logged. |

### State and evidence

- Per-guard counters (`hits`, `skips`, `partial`, `full`, `timeouts`, redirects) are reported in
  the unload log line, in every `[mw] alive` watchdog line and in the loader's
  `red4ext/logs/hookstats.json` (installed / image offset / hit counts per hook).
- The plugin logs at load, config read, guard attach, timeouts/skips (rate-limited), unload and
  script-data broker chain (`macwall: …`) through the RED4ext logger **and mirrors every line to
  stdout/stderr as `[mw] …`**. RED4ext names a per-plugin log file from the dylib stem
  (`macwall_gateway-<ts>.log`) but its startup log rotation prunes files whose prefix does not
  match the lowercased display name (`MacWall Gateway` → `macwall gateway`), so the file is
  deleted on every boot; the `[mw]` mirror keeps the diagnostics in the captured launch log.
- Guard skip/redirect diagnostics on stdout carry the stale control pointer, both weak-handle
  pairs, the released pair, and — for guard #3 — the target vtable, event class hash and, for
  the first two skips, the target's first 0x60 bytes.

### Build and install

```bash
cmake -S porting/macwall_gateway -B <build-dir> -G Ninja -DCMAKE_BUILD_TYPE=Release
codesign --force --sign - <build-dir>/macwall_gateway.dylib
```

The CMake project builds an arm64 `.dylib` (macOS deployment target 15.5), links only AppKit
(the ObjC++ process-state helpers) and includes the macOS RED4ext SDK headers; engine symbols
resolve at runtime (`-undefined dynamic_lookup`). `scripts/install_epic.sh` installs the built
`macwall_gateway.dylib` to `<game>/red4ext/plugins/macwall_gateway/` (ad-hoc signed) and moves
any legacy `inkguard` plugin out of `plugins/` so only MacWall Gateway hooks the helper.
`scripts/verify.sh` expects the full eight-plugin set, `macwall_gateway` included.

### Honest limits

- A raw-RVA guard is version-locked; the UUID precheck refuses a different game build. Each guard
  needs its own derivation + boot verification.
- Some gaps are framework-internal and out of reach: CET `AddToInventory`/`GetSingleton`/Oodle
  names/`GameOptions`, `scripts->Add`, direct `ArchiveXL::RegisterArchive`, the two fail-closed
  audio rows. Those need CET/Codeware rebuilds or stay documented gaps.
- If a packed UI widget must use a different controller class, the archive must be repacked
  (MacWall does not rewrite packed assets). The Bool selector is the worked example: the packed
  widget uses the custom `ModStngsSelectorControllerBool` subclass, so the Mod Settings fix lives
  in that class's redscript, while the base-class `OnInitialize` wrap had to leave the native
  `OnLeft`/`OnRight` handlers in place for Native Settings UI and vanilla Options rows.
- A rule that cannot be grounded is `declined` with a reason rather than guessed.
- The root cause of stale ink objects (garbage-field layer proxies that reach guards #1–#3)
  remains unknown; the guards contain the consequence, not the cause.
- Guards #1 and #3 read `x0+0x38..0x50` before probing `x0` itself (`ProbeReadable`); a garbage
  `x0` (rather than a valid object with garbage fields) can still fault inside those detours.
  Guard #2 probes its layer pointer before touching the lock.
- The shared `MacPools.inc` list (656 generated pools) matches Epic 2.5 exports for 655 of 656
  pools plus the 7 core pools (35/35 expected RVAs); `PoolNetworkSessionRecordingTool` has no
  `PoolStorageProxy` symbols in this build, so an allocation through it would return null.

### Extending the gateway

- **Add a mod:** one `mods.yaml` entry (zip, paths, `inputs`, `scc`, in-game gate) → run
  `python3 tools/macwall_admit.py --apply <id>`. No repo code changes.
- **Add a macOS-only crash repair:** one guard in the registry (RVA, ABI, predicate) → one boot to
  verify. It automatically covers every mod that reaches that function.
- **Add a compatibility mechanism:** one rule class + applicability predicate in
  `data/compat_rules.json` → `macwall_reconcile.py --check` finds every affected mod, `--apply`
  backfills them with evidence and an `expect` guard.
- **Bridge two plugins:** chain the owner's hook (e.g. `codeware_mac_hook_chain_attach`) and route
  the data; expose/consume a stable C symbol (`modsettings_process_script_data` is the first).

### Design principles

1. **Data over code.** Manifests declare; rules act; tools check. No `if mod == X`.
2. **Evidence gates.** A rule applies only on grounded evidence (RTTI/TweakDB lookup, exact
   `expect` match); unknown stays unknown or `declined` with a reason.
3. **Fail closed.** `SKIP:reason` is never `PASS`; a broker that cannot chain logs the exact
   failure and does not silently attach.
4. **One mechanism for all mods.** A fix added for one mod must be expressible as a rule/guard and
   swept across the rest.
5. **Windows mods untouched.** Only adapters/guards/declared fixes are ours.
6. **Reversible.** Snapshot before every change; `restore.sh --snapshot`; replaced files are backed up under `_modkit_backup/`.
7. **Honest limits.** MacWall does not reimplement an engine and cannot fix CET-internal gaps.

See § 0 of `docs/WINDOWS_TO_MACOS_PORTING.md` for the layering rationale behind these rules.

## MACWALL-TUI (the terminal console)

`macwall-tui` is a single Rust binary (ratatui + crossterm) that reads the repo's real state files
and drives the existing tools — it does not re-implement staging, preflight or launching. Clean,
information-first terminal UI on the terminal default background: soft white/grey text hierarchy,
thin single-line borders, and one CP2077 yellow `#fcee0a` accent reserved for the wordmark, the
active nav label + underline, the selected-row marker, the primary launch button and footer keys.

```bash
./scripts/macwall.sh
```

The wrapper builds `tui/target/release/macwall-tui` when missing or stale, then runs it from the
repo root. Direct binary: `./tui/target/release/macwall-tui [--repo DIR] [--game DIR]`.

**Everything is clickable** (mouse capture is enabled): header nav labels, the `esc ‹ hero` link,
hero cards, launch buttons, status/filter/sort chips, search inputs, list rows, attention rows,
detail links, action bars, modal rows, buttons and footer keycaps all hover and respond to a
click. On MODS / NEXUS the wheel routes by pointer position (list card vs detail card). Keyboard
works identically, and `1`–`4` jump straight to a section.

### Layout

Content sits in a centred page container (max width 128, 1-row top/bottom padding at ≥28 rows).
Below 70 columns or 24 rows the app shows a centred `terminal too small · need 70x24` state.

Pages 1–4 (OVERVIEW, MODS, NEXUS, PERF) open with a hero-style **header block**: a big
letterspaced centred title, a thin centred rule, a blank gap row, and a centred nav line
`1 OVERVIEW   2 MODS   3 NEXUS   4 PERF` (active section yellow, bold, with a `─` underline row of exactly
the label width; every label is clickable). At the left edge of the nav row, `esc ‹ hero` jumps
directly to the HERO screen; at the right edge a faint status microline shows
`● 8/8 frameworks · <anchors> anchors · HH:MM` and, while a game session is tracked, appends
`· ● MODDED <elapsed>s`. On short terminal pages the header compresses: title, short rule and
subtitle share one row, with the nav row below.

Cards keep the thin single-line border with the title on the border and 1 column of inner
padding; 2-column/row gaps separate them. Rows right-align numbers, versions and ages. Lists use a
yellow gutter marker for the selected row and `›` for the hovered row; detail cards keep a fixed
bottom action bar with a thin rule above it.

The **footer** is a centred keycap dock on every screen. MODS and NEXUS keep only the global keys
there (`[esc] hero`, `[?] help`, `[q] quit`) — every page action lives in that page's right-pane
action bar. On narrow terminals hints drop in priority order. While a background job runs, the
dock shows a centred spinner, the job title, its last output line and a clickable `[c] console`.
Toasts float at the bottom-right of the body as a one-line coloured pill.

**Popups** (confirm, help, console, report, versions, category filter) share one content-sized
centred frame: thin single-line border on the default background, 2-column inner padding, a
centred border title that truncates with `…` if needed, and computed centring on both axes. Each
popup derives its width from its widest real line (capped at 100 columns with a 2-column screen
margin) and its height from its content (capped and scrollable where needed, 18 rows for the
console and report). Action rows (`[y] confirm` / `[n] cancel`) are centred; the help table keeps
one stable key/column grid.

### 0 HERO — landing + launch

- Wordmark `M A C W A L L` (wide-tracked caps, yellow) with a thin dim rule and the faint
  tagline `epic 2.5 — macos toolkit`, each line placed by computed centring.
- Four destination cards — OVERVIEW, MODS, NEXUS, PERF — with a glyph, name and dim descriptor
  (`system dossier`, `manifest + admission`, `expandability`, `presets + runs`); focus/hover gets a yellow border
  and `▸` marker; click or `enter` opens.
- Launch strip: `[ ▶ launch modded ]` (yellow primary) and `[ ▶ launch vanilla ]`, both behind a
  confirm modal. Optional rows appear when the terminal has room: `args` (value + `[ e ] edit`),
  the command preview for both scripts, a readiness line (`✓ game`, `✓ frameworks`, `✓ scripts`,
  `✓ inputs`, plus `● MODDED <elapsed>s` while running), then `recent runs`: up to four aligned
  rows mixing checked-boot verdicts with entries synthesized from the per-session launch logs
  (status glyph, tag, right-aligned duration, framework count, relative time).
- Launching is detached and tracked by the spawned pid. The live session is re-validated on a 2 s
  tick and again when a launch button is pressed (reaping the spawned child, with a
  `pgrep -x Cyberpunk2077` fallback for launches made outside the TUI), so quitting the game
  clears the `● MODDED <elapsed>s` pulse/microline and allows a relaunch without restarting
  MACWALL-TUI. Each launch writes its own per-session log (`macwall-launch-YYYYMMDD-HHMMSS.log`,
  newest 20 kept — a previous session's log is never truncated) and the launch toast names the file.
- Each launch also snapshots the game folder's state before the game starts (`before launch`) and
  again when the tracked session ends (`after launch`), then refreshes the state cache (see Game
  state history; `MACWALL_STATE=off` skips it).
- Keys: arrows / `h j k l` focus cards · `enter` opens · `m` / `n` launch with confirm · `e` edit
  args · `?` help · `q` quits (`esc` on HERO also quits) · `1`–`4` jump straight to a section.

### 1 OVERVIEW — system dossier

- Dossier card (full redesign): brand `MACWALL-TUI` + tagline left and `CYBERPUNK 2077 · EPIC
  2.5.0 · macOS arm64` right; the install path; a dim hairline rule; then three flowing chip
  rows separated by three cells and wrapped by width (no fixed columns, so the same design works
  wide and narrow):
  - **stack health** — `● frameworks 8/8`, `● scripts compiled` (or `! missing`), `● inputs N
    merged` (or `! N stale`), `● anchors 354 of 831`, `● game DB synced` (`! differs` / `— missing`);
  - **mod set** — `N mods` (59: the 2 dependency frameworks are hidden), `● installed N`, `◇ deferred N` (zero groups omitted), and which
    manifest is loaded: `manifest: public` or `private (full)`;
  - **activity** — `✓ last boot PASS <dur> · <mode>`, `● boots N/M passed`, `● running <t>s` while
    a launch is tracked, `● reports N`; a manifest parse error renders as a red `! manifest: …` line.
- **game state** — a compact `GAME STATE` line inside the dossier: `state clean · <7-char head> ·
  N snapshots · <age>`, `state N changes (U unexpected)` with `· R stray root entries` appended
  when the game root has strays, `state not initialised (python3 tools/macwall_state.py init)`, or
  `state unknown` when the cache is missing, unparsable or from an older schema.
- Three panels underneath: **MOD SET** (status counts; clickable **ATTENTION** list of
  deferred mods that jumps to the mod; **RUNTIME CACHE** rows for script
  cache, input fragments and address DB), **FRAMEWORKS** (RED4ext + the eight frameworks with
  versions or `MISSING`; repo health: preflight, compat rules, admit reports with ages/counts),
  **RECENT BOOTS** (boot verdicts plus hero-launch entries synthesized from the per-session
  launch logs, newest first with durations and ages; latest admit reports).
- Below 92 content columns the panels grid drops to two panels (MOD SET + FRAMEWORKS; boots
  live on the hero).
- Keys: `m` / `n` launch with confirm · `p` preflight · `v` verify · `r` reload state.

### 2 MODS — the manifest

- Slim centred clickable status row `● N · ◇ M` (installed → deferred; each chip sets that status
  filter; `f` cycles, the toolbar `status: all` clears).
- Toolbar: live search box (`[/] filter mods…`) and the `[f] status: <filter>` chip.
- Dependency framework entries (RedData, RedFileSystem — flagged by `manifest_id` in
  `data/frameworks.json`) are **not** mods: they are hidden from this page and its counts/title
  (`MOD MANIFEST · <shown>/<mods>` excludes them; with the tracked public manifest that is 59
  mods: 56 installed + 3 deferred; a local full manifest can add `local_only` entries); the
  framework stack lives on OVERVIEW →
  FRAMEWORKS and NEXUS → ported frameworks.
- 50/50 split. Left card: the resolved manifest (`private/mods.full.yaml` when present, else
  `mods.yaml`) grouped into fixed sections `installed` → `deferred`
  (a raw `status: staged` entry parses and presents as installed while the raw manifest is
  untouched), each non-empty group preceded by a faint rule header and rows sorted alphabetically.
  Columns: gutter marker, status glyph (word only on wider cards), mod name, right-aligned version
  and batch (`FW`/`SP`).
- Right card: detail with title + status tag, meta line (id/batch/tags left, version right),
  optional `installed_version` (`installed 1.5.6 · tracked candidate 1.7.0`) with a `HELD UPGRADE`
  block showing per-framework `needs ≥ <floor> · have <installed>` when the tracked candidate's
  requirements exceed the installed stack (checked against `data/frameworks.json`), in-game gates,
  exclusions, notes, source archive and report availability. A clickable `[x] on nexus` line
  switches to NEXUS and prefills its search with the mod's normalized name.
- Fixed bottom action bar: `[a] add · next boot`, `[r] remove · next boot`, `[v] versions`,
  `[x] on nexus` (labels compact as the card narrows; never clipped). The bar is load-state
  aware: `[a] add` is greyed when the mod is already loaded for the next boot (a held-upgrade
  entry with `installed_version` counts as loaded), `[r] remove` is greyed when it is not loaded,
  `[v] versions` is greyed when no catalog candidate resolves.
- Actions:
  - `a` add — the admit pipeline (`macwall_admit.py --apply <id>` behind its confirm modal,
    streamed in the console): targeted snapshot by default (`--full-snapshot` keeps the whole
    tree); on PASS the manifest status is flipped atomically to `staged` (deferred → staged;
    an already `installed` or `staged` entry is kept; failed applies leave the manifest untouched).
  - `r` remove — `tools/macwall_remove.py`: targeted snapshot of the recorded destinations + mod
    dirs to prune, delete the files the admit report recorded, prune emptied mod dirs, recompile
    the script cache with the game's `scc` when the removal set holds `r6/scripts/` paths, then
    flip the entry to `deferred`. A compile failure exits 4 with the files deleted, manifest
    untouched and an explicit inconsistent-state report.
  - `v` versions — resolve the mod's catalog candidate (`nexus:` alias first, then name matching),
    switch to NEXUS on that row and open the read-only versions overlay (probing once when
    nothing is cached).
  - `x` cross-link to NEXUS (search prefilled with the normalized name).

### 3 NEXUS — explorer

NEXUS is **read-only discovery/exploration**: it reads the local Nexus cache and classifies every
mod locally — zero API calls for browsing, filtering, searching, sorting and re-classifying.
There is no load, download, multi-select or add-from-Nexus flow.

- **Tier strip:** centred clickable chips `[all N]` and one per tier (below); counts respect the
  current non-tier filters (search, category, content, scope) and ignore the active tier filter;
  chips wrap onto extra centred rows on narrow terminals.
- **Metadata line:** `N fresh · {shown}/{cached} detailed · source · fetched Xh ago`, plus a
  right-aligned quota line (`hourly … left · daily … left`, or `catalog <total>`); an amber
  `X unparsed lines` tag when malformed JSONL lines were skipped.
- **Freshness:** mods not updated in the last 3 years are hidden by default — **1095 days**
  (`updated_at`, falling back to `created_at`; missing/unparseable dates are stale). Override with
  `MACWALL_NEXUS_MAX_AGE_DAYS`. Mods matched from `mods.yaml` (normalized exact name or a
  `nexus: <modId>` alias) are **exempt** in the TUI, and `tools/nexus_index.py` applies the same
  default (`--max-age-days`) while keeping stale manifest entries (`--ensure-manifest` backfills
  missing alias ids).
- **List card (55/45 split):** title `CATALOG · N` (or `CATALOG · shown/total` when filtered);
  search row (`/`, matches name, id, author, summary, category, tags) and clickable sort chip
  (`[s] sort: endorsements → downloads → updated → name`); filter bar chips `[g] category`,
  `[a] content` (`all` / `hide 18+` / `18+ only`), `[m] scope` (`all` / `frameworks` / `my mods` /
  `other mods`); an active filter chip is highlighted. Rows are sectioned and the filtered order
  is section-grouped (ported frameworks → my mods → other mods, sort order kept inside) so arrows
  and the scrollbar traverse linearly:
  - `── ported frameworks · N ──` (`Tier::PortedStack`, badge `◆ framework`; Windows builds of
    already-ported frameworks — RED4ext, TweakXL, ArchiveXL, Codeware, CET, Mod Settings,
    redscript, Input Loader, RedData and RedFileSystem — cannot be swapped/installed from NEXUS;
  - `── my mods · N ──` (matches a `mods.yaml` entry and is not a framework; `● installed` incl. raw `staged` /
    held-upgrade, `◇ deferred`);
  - `── other mods · N ──` (state `—`).
  Columns: focus gutter, tier glyph, MOD, STATE, right-aligned ENDORSE, DOWNLOADS.
- **Manifest matching:** normalized names matched **exact-only**; explicit `nexus: <modId>`
  aliases cover renamed installed mods (e.g. Dark Future 16300, Immersive First Person 2675,
  Immersive Third Person 32203, Preem Scopes 10021, Realistic Map 4K 17811,
  ResetAttributesAlwaysAvailable 9240, NCA Lite 10395). Prefix/containment matching was removed,
  so suffix/parenthetical collisions like `TweakXL` vs `Unlocked Attachments (TweakXL)` do not
  match. The reverse lookup for MODS `[v] versions` uses the same rule.
- **Derived views are cached**: one pass builds the filtered grouped order, display rows, tier
  counts, category counts and fresh count, keyed by query/filters/sort/catalog/manifest and the
  current day, invalidated on reclassify.
- **Detail card:** identity (name + `↗` opening the mod page in the browser, tier tag, hint line
  `[enter] versions · [o] browser · [g] category · [a] content`, author · #id, latest version,
  updated date, category + amber `18+`, tags, endorsements/downloads); counterpart block only
  when the candidate matches a manifest entry — **INSTALLED COUNTERPART** when the entry's
  effective status is installed, else **MANIFEST COUNTERPART** — with manifest name/status,
  `tracked v<manifest> · latest v<catalog>`, framework-floor comparison and clickable
  `[x] open in mods`; **VERSIONS** (`[enter] probe versions · 1 API call`, or a newest-first
  cached table capped at 5 rows with `▶` on the newest and a green `●` on the installed row,
  `+N older`, `[R] reprobe`); classification reasons; **SOFT FLAGS** (including
  `targets game 2.51 — unverified on this build (2.5.0)`); requirements against the installed stack; DLC;
  styled **SUMMARY** and **DESCRIPTION** (cleaned BBCode/HTML). Detail scrolls with `[ ]` /
  PgUp PgDn / wheel.
- **Bottom action bar:** `[o] open`, `[enter] versions`, `[x] mods` (`[x] mods` greyed when there
  is no installed counterpart); labels compact step by step as the card narrows.
- **Overlays:** the read-only versions overlay (`VERSIONS #<id> <mod name>`, newest first,
  `version · size · category · date`; the date column drops when absent; marks the installed
  counterpart row with a green `●` and a `● installed vX` summary line; probes once first when
  nothing is cached; closes on `esc`/`q`/`enter`/outside click); the **CATEGORY FILTER** modal
  (runtime category list with counts, `all categories · N` first, arrows/click move, `enter`
  applies); confirm, help, console and report overlays.
- **`r` refresh** asks to confirm and runs
  `python3 tools/nexus_index.py --refresh --limit 500 --detail-limit 500 --max-requests 60 --delay 0.8`
  as a background job (`--limit`/`--detail-limit` follow `MACWALL_NEXUS_LIMIT`/`NIGHTKIT_NEXUS_LIMIT`,
  default 500; 45 mods/page, 0.8 s paced, one validate call for quota, resumable offset, stops on
  429/5xx or low quota) and reloads/reclassifies on success.
- **Empty state:** `NO CATALOG YET` with a readiness checklist (API key, cache path, refresh
  budget, freshness window), the classification legend, and a centred clickable
  `[ r ] build explorer index` button that runs the same index refresh; guidance points at
  `tools/nexus_index.py --refresh --limit 500`, not the legacy `nexus_catalog.py`.
- `esc` order on NEXUS: clear the search query → clear active filters (tier/category/content/
  scope) → return to HERO.

### 4 PERF — settings presets and benchmark history

Settings presets and benchmark history for the game itself. The page only reads
`out/perf/state.json`; every scan and write goes through `tools/perf_bench.py`. It does not
include or drive the MacWall Observer plugin: that plugin is an observer (it measures and logs, see
below), and the fps gain measured on this Mac came from the `Stage 0 · balanced` preset this page
applies, not from the plugin.

- Status row: `presets unlocked · state <age>`, or `game running — presets locked` while a game
  session is alive (tracked session or the `pgrep` fallback, checked live; the state file's own
  `game_running` is only a scan-time snapshot and never locks).
- **SETTINGS NOW**: the watched graphics/display keys from `UserSettings.json`. Keys the selected
  preset would change show `current → target` in yellow and are kept on screen first when the
  card is short (the rest fold into `+N more`).
- **PRESETS** (`data/perf_presets.json`): `Stage 0 · balanced` and `Stage 0 · max fps`, each with
  its pending change count, `● active` when the file already matches, or the reason it is invalid
  (a value missing from the shipped `options.json` list, a user-file value list that disagrees with
  it, a type mismatch). The selected preset's description sits below.
- **BENCHMARK RUNS**: the game's own benchmark results (`benchmarkResults/*/summary.json` +
  `frames.csv`), newest first: date, output resolution, upscaler/frame generation, average fps,
  real-frame p50 and real fps (with frame generation on, `frames.csv` rows are real frames, so
  displayed and real rates are both shown). Below it the **FIT** line, `fixed ms + ms/Mpx`, a least
  squares fit over runs with frame generation, DRS and VSync off at a known fixed scale, and the
  measuring hint: main menu → Settings → Benchmark, two or three runs per preset, then `r`.
- The first visit in a session rescans automatically; `r` rescans at any time.
- Keys: `↑↓` / `j k` select a preset · `a` apply (confirm) · `b` roll back to the newest backup
  that differs (confirm) · `r` rescan. Apply and rollback refuse while the game runs, in the TUI
  and again in the tool (exit 2).

### Tiers (metadata only)

| tier | glyph | meaning |
|---|---|---|
| DROP-IN | ▲ green | no unmet requirement, no native/known-issue signal (metadata-only screen, not a guarantee) |
| PORTED STACK | ◉ cyan | framework already ported into this stack at a pinned version — the Nexus download is a Windows build, never a drop-in |
| NEEDS DEP | ◇ violet | requires a Nexus mod that is not installed (`mods.yaml` entries count as present) |
| viable @ older | ▼ amber | latest version needs a newer stack, but the probed files cache has an older version — viable compromise, floors unverified until plan |
| NEEDS BUMP | ◆ amber | description states a framework floor above the installed stack (BBCode tags tolerated) |
| KNOWN ISSUE | ! red | hi-res map retexture, conflict warning near an installed mod name, stale 1.x claim |
| NEEDS PORT | ■ magenta | native Windows plugin signals (`.dll`, `.asi`, `red4ext/plugins`, REDmod, Windows `.exe`, RED4ext-only requirement) |
| UNKNOWN | ? dim | no requirements and no file-type signal — verify the zip |

Metadata cannot see file manifests, unstated version floors or redscript shims. A DROP-IN tier
means "no metadata red flag" — never auto-admit on it; `macwall_admit.py` (tweak_lint, scc, boot)
stays the gate.

## Global keys

`1`–`4` switch sections directly · `tab` / `shift-tab` cycle · `esc` / `backspace` return to HERO
(on NEXUS `esc` first clears the search query, then active filters, then returns to HERO; `esc` on
HERO quits) · `↑↓` / `j k` move · `/` search · `c` console · `?` help overlay · `q` quits.
MODS: `a` add · `r` remove · `v` versions · `x` on nexus · `f` status filter. NEXUS: `f` tier ·
`s` sort · `/` search · `g` category picker · `a` content filter · `m` scope · `o` open browser ·
`enter` / `v` versions · `R` reprobe focused · `x` open in MODS · `r` refresh index. OVERVIEW:
`m` / `n` launch · `p` preflight · `v` verify · `r` reload. PERF: `a` apply preset · `b` rollback ·
`r` rescan.

## Game state history

`tools/macwall_state.py` keeps a git-style history of the game folder's mod-relevant state, so any
change to the install can be listed and undone.

- **What it is.** A hidden bare git database whose work tree is the game folder. There is no `.git`
  inside the game folder and nothing for you to manage: every git call sets `GIT_DIR` and
  `GIT_WORK_TREE` explicitly, disables hooks, line-ending rewriting, fsmonitor and auto-gc, and
  commits under a fixed `MacWall State <state@macwall.invalid>` identity.
- **Where it lives.** `.git/macwall-state.git` inside this checkout (`out/state/state.git` when the
  checkout has no `.git` directory; override with `--state-dir` or `MACWALL_STATE_DIR`). It is not
  in the game folder, never pushed and never cloned — there is no second repository to manage. A
  fresh clone starts empty and takes its baseline with `init`.
- **What is tracked.** Everything under the game folder except what `data/game_state.json`
  excludes: the vanilla archives, logs and volatile telemetry. Everything else is tracked,
  root-level strays included on purpose so a later cleanup is restorable. A change is `expected`
  when it matches the policy's expected paths (the mod trees the pipeline writes) and `unexpected`
  otherwise; stray files at the game root are listed separately as root strays.
- **Commands** (one example each):

```bash
python3 tools/macwall_state.py init                                  # create the db and baseline commit
python3 tools/macwall_state.py snapshot -m "message" --tag name      # commit the current state
python3 tools/macwall_state.py status                                # worktree vs HEAD, classified
python3 tools/macwall_state.py log -n 10                             # commit history
python3 tools/macwall_state.py show HEAD                             # one commit: stat + classification
python3 tools/macwall_state.py diff HEAD~1 HEAD --stat               # diff two revisions, or HEAD vs worktree
python3 tools/macwall_state.py tags                                  # list tags
python3 tools/macwall_state.py restore <rev> --path <path> --dry-run # plan a restore, write nothing
python3 tools/macwall_state.py restore <rev> --path <path> --yes     # apply it
python3 tools/macwall_state.py gc                                    # git gc (manual only)
python3 tools/macwall_state.py verify                                # vanilla manifest check (placeholder)
```

- **Restore semantics.** `restore` shows the plan first (`--dry-run` is that plan, nothing written)
  and only applies with `--yes`. It takes a safety snapshot of the current worktree before touching
  anything, refuses while the game is running (`--allow-running` overrides), and never rewrites
  history — a restore is a new commit on top.
- **Wiring.** `tools/macwall_admit.py` and `tools/macwall_remove.py` snapshot before and after
  their writes. MACWALL-TUI snapshots `before launch` before starting the game and `after launch`
  when the tracked session ends, then refreshes the status cache; the Overview `GAME STATE` line
  reads `out/state/status.json`, written by `status --write-cache` at startup, on `r` and after a
  session. `MACWALL_STATE=off` skips all of it. Exit code 3 from `snapshot` means the state db is
  not initialised yet and is treated as a silent skip.
- **Baseline cost.** About 1 minute and about 2 GB for this install (the first snapshot hashes the
  whole tracked tree).
- **Convention.** Unused things are moved to `out/dead-archive/` (compressed when large) instead of
  being deleted, so the game folder only gains what the manifest describes and a cleanup stays
  restorable.
- **Not covered.** Saves live outside the game folder and are not tracked.

## Finding breakage

Two read-only tools look for the failures that leave no crash and no error line.

```sh
python3 tools/run_report.py                 # explain the newest run; compare with the previous report
python3 tools/run_report.py --terminal F    # same, with terminal output saved from a launch outside the console
python3 tools/layout_audit.py --sdk upstream/sdk-macos-fentz26 --source upstream/archivexl-fentz26/src
```

The console runs the report by itself when a game session it tracks ends: a one-line verdict as a toast, the full text
in `out/run-reports/latest.txt`.

`run_report.py` reads the loader, plugin, CET and launch logs, `hookstats.json` and the installed mod files. It names
the functions in a `[crash]` trace, says whether plugin code was on the stack, lists installed plugins that did not
load or are gone since the last run, hooks that failed, stopped firing
or are shared between plugins, our own installs that differ from the copies kept in `private/` (listed in the
optional `private/own-installs.json`), `.xl` files that were not loaded, files that mods refer to and no installed archive
contains, and quest phases that were not merged. Findings are BROKEN (evidence of a failure), CHECK or INFO, and are
marked NEW against the previous report in `out/run-reports/`. A thing that was not logged is not called broken.
Limits: it sees only what was logged; without the recorder below, a launch outside the console needs `--terminal`
for its crash.

`porting/macwall_recorder/` is the optional **MacWall Recorder** plugin: it watches a session from inside the game and
writes one file per session (newest 20) that `run_report.py` reads. It records crashes with their stack and the last
128 resources requested, then hands over to Codeware's crash handler; a game that stops drawing for 10 s, with the
stack of every thread; and character parts whose model path is wrong: an appearance name written over the path (the
bald-V fault), a path where the name belongs, or a file that is in no archive. It never changes the game.
`scripts/install_recorder_plugin.sh` builds, tests and installs it (`--verify`, `--uninstall`).

`layout_audit.py` compiles every engine type of an SDK and compares sizes and offsets with the RTTI dump of this game
build (`out/epic_rtti_layout.json`, from a boot with `RED4EXT_DUMP_RTTI=1`). Run it before building a plugin; exit 0
means no wrong field in a type the source names. Types checked by hand are in `data/layout_reviewed.json` with the
reason. Limits: it cannot see fields the game does not reflect, raw offsets or wrong function addresses.

## State files

Read-only except the MODS `[a]`/`[r]` write paths, the PERF `[a]`/`[b]` write path and the local
Nexus cache:

- Repo state: `mods.yaml` (tracked public manifest), the optional gitignored
  `private/mods.full.yaml` local full manifest (preferred by the tools and console when present;
  `tools/manifest_public.py` regenerates the public copy), `data/frameworks.json`,
  `data/epic25_db.json`, `data/compat_rules.json`.
- Local run artifacts (gitignored): boot verdict JSONs written by `tools/classify_boot.py`,
  the preflight output of `tools/preflight.py`, the admit/remove reports written by
  `tools/macwall_admit.py` / `tools/macwall_remove.py`, and per-session launch logs
  `macwall-launch-YYYYMMDD-HHMMSS.log` (newest 20 kept).
- Game state: `out/state/status.json` (the `macwall.state.v1` summary the Overview `GAME STATE` line
  reads, written by `tools/macwall_state.py status --write-cache`) and the hidden bare database
  `.git/macwall-state.git` (see Game state history).
- PERF: `out/perf/state.json` (written by `tools/perf_bench.py state`, and again after every apply
  or rollback) and `out/perf/backups/UserSettings-YYYYmmdd-HHMMSS.json` (newest 30 kept). The game's
  `~/Library/Application Support/CD Projekt Red/Cyberpunk 2077/UserSettings.json` is written only by
  `perf_bench.py apply` / `rollback`, with the game closed: full backup first, only the changed
  `value`/`index` spans patched in place (every other byte as the game wrote it), atomic replace,
  then a re-read that verifies each target and restores the backup on any mismatch.
- Game dir: `red4ext/plugins/*/*.dylib`, `red4ext/RED4ext.dylib`,
  `red4ext/bin/x64/cyberpunk2077_addresses.json`, `r6/cache/modded/final.redscripts`,
  `r6/input/*.xml`, `r6/cache/inputContexts.xml`.
- Local Nexus cache (gitignored; load order `index.jsonl` → `catalog.jsonl` → a `sample.jsonl`
  fixture when present): `state.json` (resumable fetch offset), `files/<modId>.json` (per-mod
  file lists, only on explicit probe), `classifications.jsonl` (compact classification rows
  written by `tools/nexus_index.py` for `tools/nexus_media.py`), `images/<modId>/*` and
  `images/manifest.jsonl` (image cache written by `tools/nexus_media.py`).

## Nexus API key

`tools/nexus_catalog.py`, `tools/nexus_probe.py` and `tools/nexus_index.py` read `NEXUS_API_KEY`
from the environment, the repo-local `.nexus.env` (gitignored, mode 600), or `~/.config/nexus.env`.
The key is never printed; the REST validate response echoes it, so only non-secret fields are
kept. Observed quotas: hourly 2000, daily 20000; the GraphQL endpoint does not return `x-rl-*`
headers, so the REST validate call is made once per fetch batch to read them.

## Developer commands

```bash
cd tui && cargo build --release
cargo test --release                 # render, click-dispatch, popup + classifier tests
./tui/target/release/macwall-tui --dump --tab hero --width 120 --height 40
./tui/target/release/macwall-tui --dump --tab overview --width 120 --height 40
./tui/target/release/macwall-tui --dump --tab nexus --ansi | less -R
./tui/target/release/macwall-tui --dump --tab perf --width 120 --height 40
./tui/target/release/macwall-tui --explain   # tier census + every cached mod: tier, id, name, manifest tag, first reason
python3 tools/nexus_index.py --stats     # compact explorer index summary (no network)
python3 tools/nexus_index.py --refresh --limit 500   # metadata + batched priority detail upgrades
python3 tools/nexus_index.py --ensure-manifest       # fetch manifest alias ids missing from the index
python3 tools/nexus_index.py --self-test # offline temp-dir checks
python3 tools/nexus_media.py --stats     # image pool/selection/cache summary (no network)
python3 tools/nexus_media.py --self-test # offline temp-dir checks
python3 tools/nexus_files.py --stats     # per-mod files cache summary (no network)
python3 tools/nexus_files.py --mod-id <id>   # probe one mod's versions (1 API call, explicit only)
python3 tools/macwall_admit.py --self-test   # temp-dir status-rewrite + snapshot-plan checks
python3 tools/macwall_remove.py --help       # remove a mod from the next boot
python3 tools/macwall_remove.py --id <id> --dry-run   # list what would go, touch nothing
python3 tools/macwall_remove.py --self-test  # temp-dir refusal/dry-run/apply checks
python3 tools/macwall_state.py status        # game-folder history: worktree vs HEAD, classified
python3 -I tools/test_macwall_state.py       # temp-dir tests: snapshots, classification, restore refusals
python3 tools/nexus_catalog.py --stats       # legacy raw catalog cache summary
python3 tools/nexus_catalog.py --validate    # legacy raw catalog key + quota check
python3 tools/perf_bench.py runs             # benchmark runs: real vs displayed fps, percentiles, fit
python3 tools/perf_bench.py compare <runA> <runB>   # deltas plus the summary settings that differ
python3 tools/perf_bench.py diff stage0-balanced    # what a preset would change, and whether it is valid
python3 tools/perf_bench.py apply stage0-balanced --dry-run   # show the plan, write nothing
python3 tools/perf_bench.py rollback         # restore the newest differing backup (itself reversible)
python3 tools/perf_bench.py state            # rewrite out/perf/state.json for the PERF page
python3 -I tools/test_perf_bench.py          # temp-dir tests: byte-exact patching, refusals, rollback
python3 tools/perf_monitor.py probe          # which telemetry sources work on this Mac (no sudo needed)
python3 tools/perf_monitor.py record         # 1 Hz GPU clock/power/temps/thermal/game CPU until stop or ctrl-c
python3 tools/perf_monitor.py stop           # stop a recorder started in another terminal
python3 tools/perf_monitor.py summarize out/perf/monitor/monitor-<stamp>.jsonl
python3 -I tools/test_perf_monitor.py        # unit tests plus a short live recording on this Mac
```

`porting/macwall_observer/` is the optional **MacWall Observer** plugin (v0.5.0, renamed from
MacWall Perf, no functional change; not part of the 8-framework
stack). It is an **observer**: it measures and logs, and by default it never changes what the game
renders or how fast it runs. It is not an optimizer and has no optimization code, hook points or
config keys for one; two future directions are kept open and undecided (the plugin growing an
optimizer mode of its own, or a separate optimizer plugin built on what it measures), neither
designed or scheduled. The one non-observing path is the opt-in `fg_motion_from_scaler` experiment
(off by default, measured to save no GPU time). `./scripts/install_observer_plugin.sh` builds and
installs it into `red4ext/plugins/macwall_observer/` (`--verify-only`, `--uninstall`, `--dry-run`);
an old `red4ext/plugins/macwall_perf/` install is migrated (keeps the user's ini values, moves
`profiles/` and `live*.json*`, removes the old folder). It writes `live.json` next to the
dylib once a second (presented fps, frame and GPU-busy percentiles, command buffers per frame) and,
when a `profile.request` file appears there, captures the next 60 frames with per-encoder GPU times
(stage-boundary counters, with vertex and fragment stages split for render passes), pipeline labels or
shader function names, draw/dispatch counts and render-target formats, sizes and
load/store actions into `profiles/`. `python3 tools/perf_passes.py summarize <profile.json>` ranks the
passes by GPU time and counts load/store actions. Capture with frame generation off for the pass
map. Details: `porting/macwall_observer/README.md`.

`tools/perf_monitor.py` reads, without root: IOReport GPU clock-state residency (`GPU Stats` /
`GPUPH`; on M1 Max P1..P6 map to the 388.8–1296 MHz table by macmon's convention, and a sample with
time in an unmapped state gets a null MHz rather than a guess), IOReport GPU energy (watts), the GPU
throttler counters, IOHID die temperatures, the `com.apple.system.thermalpressurelevel`
notification, CPU cluster residency and the game's CPU per thread. macOS 27 gates the CPU/DRAM
energy counters, so CPU power is not reported. Recordings go to
`out/perf/monitor/monitor-YYYYmmdd-HHMMSS.jsonl` (gitignored). `perf_bench.py runs` and `state` join
them to each benchmark run (run folder time to `summary.json` write time) and report GPU watts,
mean GPU MHz, share of active time at the top 1296 MHz clock, die temperature, thermal pressure and
throttler counts per run.

`tools/nexus_index.py` writes the compact explorer index in two stages — Stage A lightweight
metadata pages (fresh rows only, default 1095-day window via `--max-age-days`), Stage B priority
detail upgrade for fresh non-framework rows merged into index lines — and migrates an existing
`catalog.jsonl` without network access. Stage B batches detail fetches through aliased single-mod
GraphQL lookups (30 per HTTP request: `gameId: "3333"` + `modId` String `EQUALS`, because the
live `ModsFilter` rejects `IN` lists), falling back to per-id `EQUALS` queries; detailed rows are
skipped on later runs and merges are atomic. Flags: `--refresh`, `--ensure-manifest`, `--limit`,
`--max-age-days`, `--detail-limit`, `--page-size`, `--delay`, `--max-requests`, `--stats`,
`--validate`, `--reset`, `--self-test`. `tools/nexus_media.py` prefetches/lazily caches mod
images (likely-work fresh pool `DropIn`/`FitOld`/`NeedsDep`, ranked tier → endorsements →
downloads; flags `--prefetch-good`, `--prefetch-good-adult`, `--max-age-days`, `--lazy MODID`,
`--stats`, `--dry-run`, `--reset-manifest`, `--self-test`). `tools/nexus_index.py` uses the live
media fields (`pictureUrl`, `thumbnailUrl`, `thumbnailLargeUrl`) and can backfill image URLs into
existing rows with `--refresh-media`. Tile/image rendering is not part of the TUI; the image cache
stays a standalone CLI tool.

`--tab` accepts `hero` (or `0`, the default), `overview`/`1`, `mods`/`2`, `nexus`/`3`, `perf`/`4`;
unknown names fall back to `hero`. Environment overrides:
`MACWALL_REPO` (repo root), `MACWALL_NEXUS_LIMIT` (fetch/detail cap for the NEXUS `[r]` refresh,
default 500) and `MACWALL_NEXUS_MAX_AGE_DAYS` (freshness window in days, default 1095); legacy
`NIGHTKIT_*` spellings are still honored.

Visual test hook: `--dump` renders one frame through ratatui's `TestBackend` (no TTY needed), with
`--ansi` for 24-bit colour or plain text for layout checks.
