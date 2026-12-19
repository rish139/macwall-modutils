# MACWALL

*The macwall-modutils repository — a macOS modding toolkit for Cyberpunk 2077 on the Epic Games Store 2.5.0 build.*

Built for macOS on Apple Silicon, it ships a native guard plugin (**MacWall Gateway**), framework port sources and patches (ArchiveXL, Mod
Settings, Codeware, Cyber Engine Tweaks, RedData, RedFileSystem, a plugin-less Input Loader), evidence-gated declarative
compatibility rules, a manifest-driven admission and verification pipeline, an Epic-specific address
database with the reverse-engineering tooling that produced it. The repo also includes **MACWALL-TUI**,
a terminal console over the same state. The core idea is that **Windows mods stay exactly as their
authors ship them; macOS fixes live in the platform layers below the mod** — guards, framework ports
and declarative rules ([docs/WINDOWS_TO_MACOS_PORTING.md](docs/WINDOWS_TO_MACOS_PORTING.md) § 0).

## Screenshots

MACWALL-TUI — hero launcher and system overview:

| Hero — launch and health checks | Overview — system dossier |
|---|---|
| ![MACWALL-TUI hero screen](docs/assets/macwall/macwall-hero.png) | ![MACWALL-TUI overview screen](docs/assets/macwall/macwall-overview.png) |

See [docs/MACWALL.md](docs/MACWALL.md) for every screen, keybinding and developer command.

## Requirements

**Game.** Cyberpunk 2077 from the Epic Games Store, version **2.5.0**, `CFBundleVersion`
**5814786**, Mach-O UUID **C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6**. The install scripts, the address
database and the gateway's guards are all gated on this exact binary and refuse anything else:
`scripts/install_epic.sh` exits on a UUID or `CFBundleVersion` mismatch, and MacWall Gateway checks
the image UUID before attaching any hook.

**Platform.** macOS on Apple Silicon (arm64). The native builds target macOS 15.5 as the deployment
floor.

**Framework stack.** The framework stack ships as a GitHub Release bundle
(`macwall-frameworks-epic25-*.zip`) built from the pinned upstream revisions listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); `scripts/install_frameworks.sh` installs it
under `$GAME/red4ext/` — it fetches the bundle with `gh`, or takes a manually downloaded bundle
with `--bundle <path-to-zip-or-dir>`. **The current release bundle is stale**
(`out/macwall-frameworks-epic25-v0.1.0.zip` predates the ArchiveXL port and the Codeware R23
build, and RedData/RedFileSystem are not in it); it must be rebuilt before release. This
repository carries the framework sources, patches and port notes, and building from source
remains documented in the `porting/*/README.md` files for those who want it. The framework stack
is RED4ext plus eight frameworks — TweakXL, ArchiveXL, Codeware, CET, Mod Settings, MacWall
Gateway, RedData and RedFileSystem (the last two are dependency frameworks: JSON/UUID and
file-I/O natives). The versions this toolkit's manifest, rules and console are pinned against
live in [data/frameworks.json](data/frameworks.json):

| Component | Version | Notes in this repo |
|---|---|---|
| RED4ext loader | 1.29.1 | macOS 2.5 lineage |
| TweakXL | 1.11.4 | macOS 2.5 build |
| ArchiveXL | 1.27.4 | [porting/archivexl/](porting/archivexl/README.md) — macOS 2.5 port with tracked diff `archivexl-epic25-mac.diff`: 2.5 `.xl` scope, streaming-block merging on by default, sector hide fix, wardrobe deadlock fix; `QuestPhase`/`RegisterSpots` stay off |
| Codeware | 1.21.2 | [porting/codeware/](porting/codeware/README.md) — tracked diff against the macOS fork |
| Cyber Engine Tweaks | 1.38.1 | [porting/cet/](porting/cet/README.md) — build notes and clipboard patch |
| Mod Settings | 0.2.30 | [porting/modsettings/](porting/modsettings/README.md) — full macOS port sources, built by `scripts/build_modsettings.sh` |
| MacWall Gateway | 1.5.1 | [porting/macwall_gateway/](porting/macwall_gateway/) — built from this repo |
| RedData | 0.11.1 | [porting/reddata/](porting/reddata/README.md) — dependency plugin (JSON + UUID natives) rebuilt from upstream source; installed by `scripts/install_epic.sh` |
| RedFileSystem | 0.16.1 | [porting/redfilesystem/](porting/redfilesystem/README.md) — dependency plugin (file I/O natives) rebuilt from upstream source; installed by `scripts/install_epic.sh` |
| Input Loader | — | no plugin: [tools/input_loader_mac.py](tools/input_loader_mac.py) merges `r6/input/*.xml` fragments into the game's input configs statically |

**Tooling.**

- **Python 3** — bash and Python drive everything. Most `tools/*.py` are stdlib-only; extras are
  needed only by specific tools: **PyYAML** for `tools/tweak_lint.py` (`tools/macwall_admit.py`
  uses it when present and falls back to a built-in parser), **numpy** and **capstone** for the
  dylib stages of `tools/preflight.py` (via `tools/hook_preflight.py`), `numpy` +
  `msgpack` for `tools/image_index.py`.
- **bash** and the macOS developer tools (`dwarfdump`, `codesign`, `PlistBuddy`) for the install,
  snapshot, restore and verify scripts.
- **CMake (≥ 3.24), Ninja and Apple clang** to build MacWall Gateway, plus the macOS RED4ext SDK
  headers checked out at `upstream/RED4ext.SDK-macos` (gitignored; the fork is named in
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
- **Rust / Cargo** only to build the MACWALL-TUI console from source; a prebuilt
  `tui/target/release/macwall-tui` is accepted as-is.
- **Optional: a Nexus API key** for the read-only Nexus explorer — `NEXUS_API_KEY` in the
  environment, in the gitignored `.nexus.env` in the repo, or in `~/.config/nexus.env`. The key is
  never printed, and nothing installs from Nexus.

## Status

### Installed and working (44 entries: 42 mods + 2 dependency frameworks)

The manifest [mods.yaml](mods.yaml) holds 47 entries: **44 `installed`** — 42 mods plus the 2
dependency framework plugins (RedData and RedFileSystem, listed in the framework stack above) —
**0 `staged`**, and **3 `deferred`**. Status vocabulary is only `installed`, `staged`,
`deferred`. The MACWALL-TUI console hides the 2 dependency frameworks and presents **45 mods:
42 installed · 3 deferred**. Cyberware-EX (1.5.6) and Equipment-EX (1.2.9) are `installed`
entries; their newer zips (1.7.0 and 1.3.1) declare framework minimums above the installed stack
and are held upgrades — the console keeps proposing the upgrades, which is neither a blocker nor
a deferral. Every installed mod's in-game verification gate and its recorded result live on its
own manifest entry. Native Settings UI is a CET Lua library installed as a mod entry, not a
RED4ext plugin: the eight plugin frameworks in `data/frameworks.json` are unchanged.

| Mod | Manifest id | Version |
|---|---|---|
| Deceptious-family mod 10 | `deceptious_family_10` | 2.0.1 |
| All Vanilla Clothes Atelier Store | `all_vanilla_clothes_atelier` | 1.0 |
| Always First Equip | `always_first_equip` | 2.2.3 |
| Deceptious-family mod 08 | `deceptious_family_08` | 1.3.0 |
| Californication | `californication` | 3.1.2 |
| Christmaspunk 2077 - Icy Frost | `icy_frost` | 1.1.5 |
| Combined Cyberware | `combined_cyberware_tweaks` | 1.0.6 |
| Cyberware-EX | `cyberware_ex` | 1.5.6 |
| Dark Future | `dark_future` | 3.0.0 |
| Deceptious Quest Core | `deceptious_quest_core` | 3.3.3 |
| Deceptious Quest Core Utilities and Settings | `deceptious_quest_core_utilities` | 1.3.2 |
| Encore | `encore` | 3.2.2 |
| Equipment-EX | `equipment_ex` | 1.2.9 |
| Extra Iconics | `extra_iconics` | 2.3.2 |
| Faster Checkpoints | `faster_checkpoints` | 1.2.0 |
| Hot Fuzz | `hot_fuzz` | 3.1.4 |
| HUD Painter | `hud_painter` | 1.4.1 |
| Immersive First Person | `immersive_first_person` | 2.2.0 |
| Immersive Third Person - Best Of Both Worlds V2 | `immersive_third_person` | 2.0.1 |
| Immersive Timeskip | `immersive_timeskip` | 2.2.3 |
| Inventory Adjustments Hub | `inventory_adjustments_hub` | 1.5 |
| Deceptious-family mod 02 | `deceptious_family_02` | 2.4.3 |
| Level 80 CAP | `level_80_cap` | 1.0.0 |
| Native Settings UI | `native_settings_ui` | 1.97 |
| Night City Alive - Lite (Standard Density) | `nca_lite` | 2.3.3 |
| Deceptious-family mod 09 | `deceptious_family_09` | 1.5.1 |
| Deceptious-family mod 11 | `deceptious_family_11` | 2.6.4 |
| Preem Scopes | `preem_scopes` | 0.17.2 |
| Deceptious-family mod 05 | `deceptious_family_05` | 3.6.0 |
| Deceptious-family mod 06 | `deceptious_family_06` | 3.5.1 |
| ResetAttributesAlwaysAvailable | `reset_attributes_always_available` | 1.0.0.8 |
| Deceptious-family mod 07 | `deceptious_family_07` | 4.0.1 |
| Deceptious-family mod 04 | `deceptious_family_04` | 2.5.3 |
| Deceptious-family mod 01 | `deceptious_family_01` | 2.1.0 |
| Deceptious-family mod 03 | `deceptious_family_03` | 1.0.0 |
| Skip Intro Logos | `skip_intro_logos` | 2.5 |
| They Will Remember | `they_will_remember` | 3.1 |
| Trigger Mode Control | `trigger_mode_control` | 3.0.4 |
| Unlocked Attachments | `unlocked_attachments` | 1.0.1.8 |
| VanillaPlus Series - AutoDrive Unleashed | `auto_drive_unleashed` | 1.0.0 |
| Virtual Atelier | `virtual_atelier` | 1.6.4 |
| Weeee (New H10 Exit) | `weeee_new_h10_exit` | 2.0.5 |

Where a mod has a real caveat, it is recorded on the manifest entry as a fact:

- **Cyberware-EX / Equipment-EX** — 1.5.6 and 1.2.9 are installed and working; the 1.7.0 / 1.3.1
  zips declare framework minimums above the installed stack (TweakXL 1.12.x, Codeware 1.21.3+,
  ArchiveXL 1.28.8) and are held for a combined framework-upgrade pass. The console keeps
  proposing those upgrades; they are not a blocker and not deferred.
- **Deceptious-family mods** — all 15 were confirmed working in game on 2026-12-19; the 19 entries
  admitted in the two batches that day (Native Settings UI, Deceptious Quest Core, DQC Utilities
  and the 16 Deceptious addons) are installed.
- **Always First Equip** — a declared compile shim (`porting/alwaysfirstequip/AlwaysFirstEquipShim.reds`)
  staged by the pipeline supplies the one method the mod's script calls that game 2.5.0 does not
  define; the recorded cost: no forced first-equip when a dual-wield pair forms.
- **Extra Iconics** — seven of its TweakDB records come from Trigger Mode Control (stage the two
  together); a declared rule rewrites four YAML nodes at admit time.
- **Immersive First Person / Immersive Third Person** — the Windows DLLs are excluded; the Lua
  and script parts work, so live height adjustment, near-camera head fade, sprint direction and
  the pickup-range slider are the unavailable parts.
- **Immersive Timeskip** — a declared rule flips the author's own config switch so the hub Wait
  button opens the mod's menu.
- **Inventory Adjustments Hub** — `darkFutureSupport.reds` is excluded (a compiler cross-file
  limit), so Dark Future's backpack needs-bar tinting is lost; the rest of the mod is active.
- **HUD Painter** — runs with no repo-owned script. Importing styles copy resolved
  `MainColors.*` values when compiled and never refresh them, so a preset change through Apply
  reaches them only after a restart (the next launch applies the active preset fully at boot).
  A new `FROST WHITE PURPLE` preset ships in `porting/hudpainter/` and `r6/storages/HUDPainter/`;
  literal-colour `buttons_pause_menu.inkstyle`/`common_button.inkstyle` and
  `base_buttons.inkwidget`'s nonexistent `MainColors.MindBlue` stay unpaintable.
- **Unlocked Attachments** — targets ranged-weapon blueprints only; a katana
  taking no attachments is expected behaviour.
- **All Vanilla Clothes Atelier Store** — an atelier store built on Virtual Atelier; stage it after
  `virtual_atelier`.
- **They Will Remember** — hub menu, kill counts and district messaging verified; the
  hostile-district warning row was not reachable on the recorded save.

### Deferred — not installed (3)

| Mod | Manifest id | Version | Why |
|---|---|---|---|
| In-World Navigation | `in_world_navigation` | 0.1.25 | the Windows DLL draws the route arrows and its redscript declares the DLL's natives — needs an arm64 port first |
| Native Interactions Framework | `native_interactions` | 1.1.5 | declares ArchiveXL 1.28.0 and CET 1.38.1 minimums (installed ArchiveXL is 1.27.4) and assumes `entSpawner` is installed |
| Realistic Map 4K | `realistic_map_4k` | 1.0.0 | map flicker and stutter on this Mac renderer while the vanilla map stays smooth; the archive is kept aside, and a 16K variant is not a fix |

### How the set installs

- **36 of the 42 installed mods run with their own files untouched, byte for byte** — 13 need no
  fixes, 20 needed our framework/port fixes, and 3 needed installer-side handling only
  (`dark_future` and `trigger_mode_control`: input XML merge; `icy_frost`: FOMOD option pick).
  Nothing is hand-patched and no zip is repacked.
- **6 installed mods are changed**: `always_first_equip` (added compile shim script),
  `extra_iconics` (one YAML rewritten by the compat rule), `immersive_timeskip` (one
  `Config.reds` line flipped by rule), `immersive_first_person` and `immersive_third_person`
  (Windows DLLs excluded; optional native features absent), and `inventory_adjustments_hub`
  (optional `darkFutureSupport.reds` excluded).
- **The 2 dependency framework plugins** (`red_data`, `red_file_system`) have their Windows DLL
  replaced by the arm64 dylibs built from upstream source in `porting/reddata/` and
  `porting/redfilesystem/`; their script files are the authors' own.
- **FOMOD zips are selected in the manifest, not repacked**: `pick:` lists the top-level option
  folders to stage (`00 Theme/` + `01 Dark Background/` is how Icy Frost 1.1.5 is installed); the
  prefix is stripped before the normal mapping contract, everything else (unchosen options,
  `fomod/` metadata, screenshots) is skipped, and the zip stays unmodified.
- **Two entries ship TweakXL YAML only** (Combined Cyberware and Unlocked Attachments) and were
  installed before the manifest existed; their `zip:` is null, so pass `--zip <path>` when
  re-admitting them.
- **HUD Painter**'s zip is untouched and it needs no repo-owned script; it relies on the
  framework/port fixes (Codeware names + state persistence, RedData, RedFileSystem) and ships the
  new `FROST WHITE PURPLE` preset (`porting/hudpainter/`, `r6/storages/HUDPainter/`). The
  importer fix was retired 2026-12-20 after an A/B test showed no visible difference at boot; it
  is archived in `porting/hudpainter/archive/`.

Windows-native `.dll` payloads are refused by the pipeline's path mapping or excluded per entry;
where that costs something, the cost is written on the manifest entry rather than hidden.

### What the toolkit does

| Part | State | Where |
|---|---|---|
| Install / verify / snapshot / restore / launch scripts | working; gated on Mach-O UUID and `CFBundleVersion` | `scripts/` |
| MacWall Gateway 1.5.1 | source in repo, builds to an arm64 dylib, installed by `scripts/install_epic.sh` when built: three guards, liveness watchdog, inter-plugin broker, admission gateway | [porting/macwall_gateway/](porting/macwall_gateway/) |
| Compatibility rule engine | working: evidence-gated rules with applicability predicates and `expect` guards, including `declined` decisions with their reasons | [data/compat_rules.json](data/compat_rules.json), `tools/macwall_rules.py`, `tools/macwall_reconcile.py` |
| Admission / removal pipeline | working: path translation, atomic staging, rules, `tweak_lint`, input merge, `scc`, preflight, targeted snapshot, verbatim report, atomic status rewrite | `tools/macwall_admit.py`, `tools/macwall_remove.py`, `tools/manifest_status.py` |
| MACWALL-TUI console | working: HERO / OVERVIEW / MODS / NEXUS, driving the existing tools | `tui/` |
| Read-only Nexus explorer | working with an API key: local index, tier classification, on-request version probe, image cache | `tools/nexus_index.py`, `tools/nexus_files.py`, `tools/nexus_media.py` |
| Static checks | working: `tweak_lint`, `table_lint`, `hook_preflight`, `plugin_loadcheck`, `gen_tables`, orchestrated by `preflight.py` | `tools/` |
| Framework ports | sources/patches/notes in repo; binaries installed from the release bundle by `scripts/install_frameworks.sh` or built from the tracked sources/patches: Mod Settings (full overlay + build script), ArchiveXL (tracked macOS 2.5 port in `porting/archivexl/`), Codeware (diff), CET (notes + patch), RedData (JSON/UUID dependency framework plugin, full macOS port in `porting/reddata/`), RedFileSystem (file-I/O dependency framework plugin, full macOS port in `porting/redfilesystem/`), Input Loader (plugin-less Python tool) | `porting/`, `tools/input_loader_mac.py` |
| Address database | 354 verified anchors of 831 entries, derived for this exact binary, plus the RE and scoring tools | [data/epic25_db.json](data/epic25_db.json), [data/anchors.json](data/anchors.json), `tools/` |

Deliberately out of scope: there is **no automatic mod download** from Nexus (the key is used for
read-only catalog queries; you fetch mods yourself); **Windows-native `.dll` payloads are not
loaded** (refused or excluded, with the remaining parts of a mod free to work); **packed UI widgets
are not rewritten** — a widget that must use a different controller class needs its archive
repacked.

## Quick start

```bash
git clone <repository-url> macwall-modutils
cd macwall-modutils

# 1. Repo-side install: detect the Epic install, gate the build, install address DB,
#    config and the modded launcher, and report framework-stack status.
./scripts/install_epic.sh
```

`install_epic.sh` finds the game through `scripts/detect_epic.sh`; pass a path as an argument or
set `GAME_DIR=/path/to/Cyberpunk2077` to override. It refuses a different build, backs up every file
it replaces under `$GAME/_modkit_backup/`, and never writes `r6/cache/final.redscripts`.
`--verify-only` runs every check with no writes. It does not install the framework stack: it reports
which of its components it found under `$GAME/red4ext/` (loader, TweakXL, ArchiveXL, Codeware, CET,
Mod Settings), and installs MacWall Gateway when that has been built.

```bash
# 2. Install the framework stack: downloads the framework bundle from GitHub Releases
#    (macwall-frameworks-epic25-*.zip, via gh); pass --bundle <path> for a manual download.
./scripts/install_frameworks.sh
```

`install_frameworks.sh` gates the same build, installs the bundle payload under `$GAME/red4ext/`,
backs up every file it replaces under `$GAME/_modkit_backup/frameworks-<stamp>/`, and never touches
`r6/`, `Mods`, the launcher or `config.ini` (an existing `mod_settings/user.ini` is kept as-is).
`--verify-only` runs the gate, `codesign --verify` and the stack status check with no writes.

The current release bundle is stale (`out/macwall-frameworks-epic25-v0.1.0.zip` predates the
ArchiveXL port and the Codeware R23 build; RedData/RedFileSystem are not in it) and must be
rebuilt before release.

```bash
# 3. Build MacWall Gateway (needs the macOS RED4ext SDK headers in upstream/RED4ext.SDK-macos).
cmake -S porting/macwall_gateway -B out/macwall-gateway-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out/macwall-gateway-build
codesign --force --sign - out/macwall-gateway-build/macwall_gateway.dylib
./scripts/install_epic.sh          # re-run to install the built dylib into red4ext/plugins/macwall_gateway/
```

```bash
# 4. Add a mod. Put its zip in zips/ (repo-local, gitignored), ~/Downloads, or a
#    directory named by ZIPS_DIR, then plan and apply it by manifest id.
python3 tools/macwall_admit.py --list
python3 tools/macwall_admit.py --plan always_first_equip
python3 tools/macwall_admit.py --apply always_first_equip
python3 tools/macwall_admit.py --zip ~/Downloads/SomeMod-1234-1-0.zip --apply <manifest-id>
python3 tools/macwall_admit.py --apply <manifest-id> --boot   # also print the manual boot/classify commands
```

`--apply` snapshots first (targeted by default: only the paths it writes), stages atomically, runs
the compatibility rules, `tweak_lint`, the input merge, `scc` and preflight, and writes a verbatim
report. It never launches the game.

```bash
# 5. Check the install and the rule set.
python3 tools/macwall_reconcile.py --check
./scripts/verify.sh
```

`verify.sh` is read-only: binary UUID, address-DB counts, the eight frameworks with `codesign --verify`,
and the modded script cache. `r6/cache/modded/final.redscripts` is produced by the first `--apply`
of an `scc: true` mod — the vanilla blob is never touched — and `verify.sh` reports it as MISSING
until then.

```bash
# 6. Console.
./scripts/macwall.sh               # builds tui/target/release/macwall-tui when missing or stale, then runs it
./tui/target/release/macwall-tui --help
```

```bash
# 7. Remove a mod, or roll back.
python3 tools/macwall_remove.py --id reset_attributes_always_available --dry-run
python3 tools/macwall_remove.py --id reset_attributes_always_available
./scripts/snapshot.sh                                      # full offline snapshot -> out/snapshots/
./scripts/snapshot.sh --path r6/scripts --path r6/tweaks   # targeted snapshot of named paths
./scripts/restore.sh --snapshot out/snapshots/<file>.tar.gz
```

`macwall_remove.py` snapshots the destinations it is about to delete, removes the recorded files,
prunes emptied mod directories, recompiles the script cache when `r6/scripts` is touched, and flips
the manifest status only after a successful compile. Launches: `$GAME/launch_epic_modded.sh` for the
modded stack, `./scripts/launch_epic_vanilla.sh` for the store's vanilla launch (`--direct` execs
the local binary unmodded).

## Repository layout

```
macwall-modutils/
├── scripts/     install_epic, install_frameworks, detect_epic, verify, snapshot, restore, boot_test,
│                launch_epic_vanilla, build_modsettings, macwall (console launcher)
├── tools/       admission + rules (macwall_admit, macwall_reconcile, macwall_remove, macwall_rules,
│                manifest_status, tweak_lint), static checks (preflight, hook_preflight, table_lint,
│                plugin_loadcheck, plugin_triage, gen_tables), input merge (input_loader_mac),
│                boot verdicts (classify_boot, launch_check), Nexus tooling (nexus_index,
│                nexus_files, nexus_media, nexus_catalog), RE + anchor derivation (armxref, callgraph,
│                sig_scan, score_candidates, anchor_provenance, export_anchors, gen_mac_names, …)
├── data/        epic25_db.json + anchors.json (Epic 2.5 address data), compat_rules.json,
│                frameworks.json (installed framework versions), db_corrections.json,
│                hash_names.json, re_evidence.json, base/ (Steam 2.5 DBs used as references), backup/
├── porting/     macwall_gateway/ (guard plugin CMake project), modsettings/ (macOS port overlay),
│                archivexl/ (macOS 2.5 port + tracked diff), hudpainter/ (preset; retired
│                importer fix in archive/), codeware/ (diff), cet/ (build notes + patch),
│                reddata/ + redfilesystem/ (dependency framework plugin ports), alwaysfirstequip/,
│                extraiconics/, immersivetimeskip/, virtualatelier/ (compat notes and the one shim)
├── config/      config.ini (red4ext), launch_epic_modded.sh, oracle/test launcher variants
├── docs/        engineering notes, porting playbook, philosophy, console and gateway reference
├── tui/         MACWALL-TUI console: Rust + ratatui crate, binary `macwall-tui`
├── mods.yaml    per-mod manifest: zip, destinations, requires, inputs, scc, rules, excludes,
│                stage_files, pick (FOMOD option folders), in-game gates, notes
├── THIRD_PARTY_NOTICES.md
└── LICENSE
```

Gitignored and local only: `upstream/` (third-party checkouts the builds need), `out/` (builds,
reports, snapshots), `zips/` (your mod zips), `cache/` (Nexus cache), `logs/`, `epic/`,
`tui/target/`, `.nexus.env`, and game-derived binaries (`*.dylib`, `*.archive`, `*.xl`,
`*.redscripts`).

## Documentation

| Document | What it covers |
|---|---|
| [docs/WINDOWS_TO_MACOS_PORTING.md](docs/WINDOWS_TO_MACOS_PORTING.md) | Reusable playbook for porting a Windows RED4ext plugin or framework to the Epic 2.5 arm64 build: recon, address model, Windows→macOS substitutions, the boot loop, pitfalls, checklist and cost model; § 0 is the porting philosophy (fix the layer you own, not the mod) with five case studies |
| [docs/MACWALL.md](docs/MACWALL.md) | Reference for MacWall Gateway (guards, `macwall.ini`, watchdog, broker, limits) and the MACWALL-TUI console (screens, keys, tiers, state files, developer commands) |
| [docs/JOURNEY.md](docs/JOURNEY.md) | Engineering history of the Epic 2.5 port: the disproved premise, the crash → cause → fix record, the measured cost model, reproduction steps |
| [docs/LESSONS.md](docs/LESSONS.md) | Distilled lessons: per-framework findings, the recurring bug-class catalog, verification methodology, a symptom → first-check table |
| [docs/RE_NOTES.md](docs/RE_NOTES.md) | Reverse-engineering notes on the two ink clone pairs (`InkWidgetLibrary_AsyncSpawnFromLocal`, `InkLayer_AttachWidgetTree`) and the corrected Epic rows |
| [docs/ANCHORS.md](docs/ANCHORS.md) | Generated table of the 354 verified Epic 2.5.0 anchors: name, hash, segment and offset |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Upstream projects and authors, per-mod credits, related projects surveyed, trademark notice |

## Honest limits

- **One build.** Epic 2.5.0 arm64, UUID `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`. Guards are raw
  RVAs gated by the image UUID, so they refuse any other build by design; each new crash needs its
  own derivation and boot verification.
- **No automatic downloads.** The Nexus tooling reads a local cache and classifies it; nothing
  installs from Nexus, and the API key is used for read-only queries only.
- **The engine is not reimplemented.** Gaps that live inside CET (`AddToInventory`, `GetSingleton`,
  Oodle names, `GameOptions`, `scripts->Add`, direct `ArchiveXL::RegisterArchive`) need CET or
  Codeware rebuilds, or stay documented as gaps.
- **Windows-native payloads stay out.** A `.dll` in a mod zip is refused by path mapping or excluded
  per manifest entry; the mod's redscript, Lua, tweak and archive parts may still work — or the mod
  needs an arm64 port first.
- **The cause is unknown, the consequence is contained.** The origin of the stale ink objects that
  guards #1–#3 handle is unresolved; the guards contain the consequence, not the cause.
- **Packed assets are not rewritten.** If a packed UI widget must use a different controller class,
  its archive has to be repacked.
- **The bundled `scc` cannot cross-file `@wrapMethod` a mod-added method**, which is why Inventory
  Adjustments Hub's `darkFutureSupport.reds` is excluded.
- **The ArchiveXL port is fail-closed where 2.5 layouts are unverified.** Streaming-block merging
  is on by default (`ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out); `QuestPhase`
  (`ARCHIVEXL_MAC_QUESTPHASE=1`) and `AIWorkspotManager::RegisterSpots` (`ARCHIVEXL_MAC_SPOTS_HOOK=1`)
  stay off.
- **A rule that cannot be grounded is `declined`** with its reason on the record, not guessed.

## Open items

- Release bundle rebuild (`out/macwall-frameworks-epic25-v0.1.0.zip` is stale: it predates the
  ArchiveXL port and the Codeware R23 build, and RedData/RedFileSystem are not in it).
- CET: `SharedTargetOwner` 2.3.1 RVAs; `Query` reports 1.38.0.
- Lag case (dense crowds).
- In-World Navigation arm64 DLL port.
- Framework-bump campaign (TweakXL 1.12.x / ArchiveXL 1.28.x / Codeware 1.21.4) unlocks
  Cyberware-EX 1.7.0, Equipment-EX 1.3.1 and Native Interactions.
- `RegisterSpots` / `QuestPhase` 2.5 layout validation.
- Guard #2 (`attach-controller-lock`): installed hook reports 0 hits/timeouts in the latest boots;
  verify on a TWR-tab repro (`docs/MACWALL.md`).

## Related macOS projects

Other public macOS Cyberpunk modding projects, as surveyed for reference (details, authors and what
None of them targets the Epic Games Store build — every kit below is Steam- or GOG-locked, and
several explicitly refuse Epic builds; macwall-modutils is currently the only public option for
the Epic build.
was read for comparison are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); no code from them
is included here):

| Project | Target | What it is |
|---|---|---|
| [cp2077-macos-modkit](https://github.com/WisperingtoYou/cp2077-macos-modkit) | Steam 2.3.1 | macOS modding kit: RED4ext, CET, Codeware, TweakXL, ArchiveXL, Input Loader, Mod Settings, redscript, gpuguard, exEntitySpawner shim, Swift launcher |
| [nightcity-console-mac](https://github.com/ysrdevs/nightcity-console-mac) | 2.5.0 host | Native CET-style console: Metal overlay, item browser, teleport and cheats, bundled framework set, selected Lua mods |
| [cp2077-macos-input-fix](https://github.com/tobiasbarthold/cp2077-macos-input-fix) | macOS input | `tweakdb.bin` slide-camera patch tool; diagnostics of macOS Game Mode CGEventTap input stalls |
| [NightCity-Mod-Manager](https://github.com/chenxi101217/NightCity-Mod-Manager) | Apple Silicon | Swift mod manager: preview/plan install, dependency check, rollback history; also a CrossOver profile |
| [cp2077-macos-archive-loader](https://github.com/JoshuSnuff/cp2077-macos-archive-loader) | GOG 2.5.0 | Archive loading without ArchiveXL: patches official `.archive` files on launch and restores them; offline TweakDB edits |
| [cyberpunk-mac-modding](https://github.com/HeyImBG/cyberpunk-mac-modding) | Native Mac 2.5.0 | Field guide plus five small example `.script` mods |
| [cp2077-mac-port](https://github.com/andr0s/cp2077-mac-port) | Steam 2.5.0 | Native builds of RED4ext, CET, TweakXL, ArchiveXL, Codeware, AudioXL and redscript from reviewed sources; Mod Settings not ported |
| [BWMS — Black Wall Mod System](https://github.com/Blackwall-sys/black-wall-mod-system) | Steam 2.5 | Rust-based mod system with its own runtime, an in-game console with live TweakDB editing, and an address-table generator; the installer refuses GOG and Epic builds |
| [CyPort](https://github.com/Thijs2004/CyPort) | GOG 2.3.1–2.51 (iOS) | iOS-side launcher and mod loader; treats the Epic and Mac App Store builds as untested |

## Upstream projects this build stands on

The frameworks above were only possible to port because of these upstream projects; the exact revisions are pinned in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md):

| Project | Pinned revision | Why it mattered |
|---|---|---|
| [RED4ext.SDK-macos](https://github.com/jackmaxwil/RED4ext.SDK-macos) / [fentz26 fork, `game-2.5`](https://github.com/fentz26/RED4ext.SDK-macos/tree/game-2.5) | `a9df0f1` / `game-2.5` `64c1cd0` | the macOS SDK forks whose address and RTTI layout is the foundation the Epic 2.5 DB derivation built on |
| [codeman101/RED4ext-macos](https://github.com/codeman101/RED4ext-macos) | `c6bc501` (v0.3.0) | the 2.5 macOS loader lineage |
| [codeman101/CyberEngineTweaks](https://github.com/codeman101/CyberEngineTweaks) `macos-upstream` | `b4a0e23` | CET port lineage (GPL-3.0); the patches here live in `porting/cet/` |
| [codeman101/cp2077-codeware](https://github.com/codeman101/cp2077-codeware) `mac-v1-1.21` | `e58683fb` | the Codeware macOS port that the Epic diff applies to |
| [fentz26/cp2077-tweak-xl-macos](https://github.com/fentz26/cp2077-tweak-xl-macos) / [fentz26/cp2077-archive-xl-macos](https://github.com/fentz26/cp2077-archive-xl-macos) | `4ba4565` / `033f7ec` | the macOS TweakXL and ArchiveXL builds and address libraries |
| [jackhumbert/mod_settings](https://github.com/jackhumbert/mod_settings) | v0.2.30 | Mod Settings upstream; the full macOS port is in `porting/modsettings/` |
| [psiberx/cp2077-codeware](https://github.com/psiberx/cp2077-codeware) / [cp2077-tweak-xl](https://github.com/psiberx/cp2077-tweak-xl) / [cp2077-archive-xl](https://github.com/psiberx/cp2077-archive-xl) | upstream, no hash pinned here | the Windows Codeware, TweakXL and ArchiveXL upstreams that everything above ports |
| [ysrdevs/nightcity-console-mac](https://github.com/ysrdevs/nightcity-console-mac) | reference only, no hash pinned here | technical notes on 2.5 used during the reverse engineering; its installed framework environment served as validation |

## License

This repository's own tools, documentation and address data are **MIT**-licensed — see
[LICENSE](LICENSE). Third-party components, upstream authors, port lineages and per-mod credits are
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

No third-party mod files are redistributed here. [mods.yaml](mods.yaml) is an install recipe — zip
name, destination mapping, framework requirements, compatibility rules and in-game gates — and the
mods themselves come from their authors. No game files are included either.

Cyberpunk 2077 is a trademark of CD PROJEKT S.A. This project is unofficial, is not affiliated with
or endorsed by CD PROJEKT RED, and ships no game content.
