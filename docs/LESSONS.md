# LESSONS — porting the Cyberpunk 2077 mod stack to macOS (Epic 2.5.0)

> **START HERE.** This is the complete, distilled record of one macOS port: **loader addressing → SDK/ABI → eight frameworks → 61 manifest entries → static tooling → native guard host → a terminal console**. It is written to be self-contained: a human or a coding assistant with no prior context should be able to act from this file alone. Terms are defined in **Glossary**; every rule is a short imperative; command names are exact.
>
> **Canonical files (these win over this summary on detail):** `mods.yaml` (the mod manifest — single source of truth), `data/compat_rules.json` and `data/db_corrections.json` (what was fixed, and what was **declined** and why), `docs/MACWALL.md` (MacWall Gateway + console), `docs/JOURNEY.md`, `docs/WINDOWS_TO_MACOS_PORTING.md`, `docs/RE_NOTES.md`, `docs/ANCHORS.md`.
>
> **Golden rules.** **MUST** snapshot before every write (`scripts/snapshot.sh --path P …`) and **NEVER** edit while the game runs. **MUST** run the static gates before any boot — a boot verifies, it never discovers. **MUST** re-sign after any byte patch (`codesign --force --sign -`). **MUST NOT** launch with `CODEWARE_MAC_DIAG=1`. **NEVER** call bare `sample`; use `/usr/bin/sample`. **NEVER** hand-edit `data/epic25_db.json`; use `tools/db_fix.py`. "Installed" is not "fired" — **PREFER** `red4ext/logs/hookstats.json` hit counts over attach lines. **MUST** read `data/compat_rules.json` before re-trying a rejected fix. Only an **in-game gate** (observed behaviour) closes a mod. **MUST** fail closed: `SKIP`/`UNKNOWN` is worth more than a guess.
>
> **Target.** Cyberpunk 2077 **2.5.0**, Epic Games Store build, macOS arm64, `CFBundleVersion 5814786`, Mach-O UUID `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`, `__TEXT` base `0x100000000`. Game tree: `/Users/Shared/Epic Games/Cyberpunk2077`. Address convention everywhere: `1:0x…` = `__TEXT` image offset, `2:` = `__DATA_CONST`, `3:` = `__DATA`.

---

## Glossary

| term | meaning in this repo |
|---|---|
| **anchor** | A verified `hash → segment:offset` entry for the Epic 2.5.0 game binary. The **address DB** is `data/epic25_db.json` (831 entries, 354 verified); the installed copy the loader reads is `<game>/red4ext/bin/x64/cyberpunk2077_addresses.json`. |
| **hash** | A 32-bit FNV-1a-style game function ID. Plugins resolve it to an address (through the DB or their own baked tables). |
| **loader** | `RED4ext.dylib` (v1.29.1) — loads plugins, runs the DB gate, resolves hooks. **Plugin** = one Mach-O `.dylib` under `<game>/red4ext/plugins/<name>/`. |
| **DLL vs dylib** | A Windows `.dll` is PE32+ x86-64 and cannot load on arm64 macOS. macOS plugins are signed arm64 **`.dylib`** files. |
| **hook / detour** | Patching a function's first instructions to jump to the replacement code and back. A **guard** is a MacWall-hosted detour that prevents a native crash. |
| **redscript / `.reds`** | The game's scripting language and source files. Compiled by the game-bundled **`scc`** into a **script blob** (`r6/cache/modded/final.redscripts`). Vanilla blob `r6/cache/final.redscripts` is never overwritten; pass the modded one with `--scriptsBlobPath`. |
| **tweak** | TweakXL YAML under `r6/tweaks/` that edits game data. A **flat** is one TweakDB record property (e.g. `attachmentSlot`). **RTTI** is the game's runtime type reflection; **ExtraFlats** is TweakXL's own schema addition. |
| **archive / `.xl`** | `.archive` = packed game data (RDAR container, Oodle-Kraken-compressed). `.xl` = ArchiveXL config (resource patches, localization links) loaded **by file extension**, not by stem. Staged archives go to `<game>/archive/Mac/mod/`. |
| **ink** | The game's UI framework (widgets, controllers, layers, `LayerProxy`). **CName** = hashed name; `CName::ToString` needs the name in the pool. |
| **CET** | Cyber Engine Tweaks: Lua modding framework + ImGui overlay. **Lua mod** = `.lua` files under `red4ext/plugins/cyber_engine_tweaks/mods/`. |
| **manifest** | `mods.yaml` — every mod's id, zip, destinations, status, requirements, flags, in-game gate, notes. The only source of truth for what is installed. |
| **gate** | A required check. **Admission pipeline**: `admit → lint → stage → boot → verdict`. **In-game gate** = the observable behaviour a human confirms in game. |
| **status** | `installed` (gate confirmed in game or verified), `staged` (admitted, boot-verified, in-game gate open; the TUI presents it as installed), `deferred` (not installed; anything not installed is deferred). The status vocabulary is only these three. Only `installed` is closed. |
| **snapshot** | Tarball of game-side state written by `scripts/snapshot.sh`. Full tree ≈ 1.4 GB; targeted (`--path`) ≈ 7.5 MB. |
| **evidence level** | How a claim is grounded — see the next section. |

### Evidence levels (every claim in the record should carry one)

| level | meaning | example evidence |
|---|---|---|
| **hypothesis** | reasoned, not tested | "the stale controller's `+0x50` owner is a layer" (later refuted) |
| **tool-verified** | a static gate passed | `table_lint` 0 FAIL, `plugin_loadcheck` layer 1 PASS |
| **boot-verified** | a launch reached the declared stage with no crash markers | `classify_boot` PASS: `rc=143`, 6 plugins, 0 attach failures |
| **in-game confirmed** | a human saw the mod's behaviour | "VA store list, search and Results all work" — recorded in `mods.yaml` |

Never promote a level by wording: a hook that is *installed* is not a hook that *fired*; a boot that *passed* is not a mod that *works*.

---

## Working rules

1. **Read the manifest and the docs first**: `mods.yaml`, then the doc for the area you touch (`docs/MACWALL.md`, the playbook (§ 0 covers which layer to fix in), a `porting/*/README.md`). Do not re-derive what `docs/`, `data/` or `porting/` already record.
2. **One writer per file.** Parallelise reading; serialise edits to the same file.
3. **Snapshot before every write**: `./scripts/snapshot.sh --path <game-relative path> …` (or `--paths-file`). Never edit files under `<game>/` while the game is running.
4. **Never launch the game** except as an explicit verification step: static gates first, **one boot per milestone**, snapshot before it, an explicit expected outcome.
5. **Never launch with `CODEWARE_MAC_DIAG=1`** — its R21 weather self-test crashes at the main menu (`Codeware.dylib+0x122c74`).
6. **Never hand-edit** `data/epic25_db.json`, `data/anchors.json`, `data/db_corrections.json` outcomes or `data/compat_rules.json` reasons. DB changes go through `tools/db_fix.py` (`data/db_corrections.json`); compatibility rules go through `data/compat_rules.json` + `tools/macwall_reconcile.py`.
7. **Check `data/compat_rules.json` and `data/db_corrections.json` before re-trying a fix.** A `declined` entry with a reason exists so the next person does not re-break the tree.
8. **Admit through the manifest, not by hand**: edit `mods.yaml` (one entry, data only), then `python3 tools/macwall_admit.py --plan <id>` → `--apply <id>`. `macwall_admit` snapshots, stages atomically, applies rules, lints tweaks, merges input, compiles with `scc` when declared, runs `preflight`, writes an admit report to the repo's local, gitignored artifact directory, and only on PASS rewrites the status.
9. **Run these exact commands** (from the repo root unless noted):

```bash
GAME="/Users/Shared/Epic Games/Cyberpunk2077"
./scripts/verify.sh "$GAME"                              # 8 frameworks + codesign + DB stats
python3 tools/db_fix.py                                  # dry run; must say nothing to change
python3 tools/preflight.py --dylib <build>/Codeware.dylib    # triage+lint+hook preflight+loadcheck+golden
python3 tools/tweak_lint.py                              # TweakXL YAML gate (0 FAIL)
python3 tools/macwall_reconcile.py --check               # compat-rule invariants
python3 tools/macwall_admit.py --plan <id>               # then: --apply <id>
python3 tools/macwall_remove.py --id <id> --dry-run      # then without --dry-run
python3 tools/input_loader_mac.py --install              # after adding r6/input/*.xml
(cd "$GAME" && engine/tools/scc -compile r6/scripts \
    -outputCacheFile r6/cache/modded/final.redscripts)   # look for "Output successfully saved"
python3 tools/launch_check.py --tag <name>               # PASS only when the menu stage is reached
python3 tools/classify_boot.py --tag <name> --rc $rc \
    --expected-plugins 6 --require-plugin "MacWall Gateway"
python3 tools/gen_mac_names.py --kraken <libkraken.dylib>   # after adding any mod with an archive
bash tools/freeze_sampler.sh <launch-log-file>           # sample a stall (uses /usr/bin/sample)
codesign --force --sign - <dylib>                        # after any byte patch
```

10. **Use `/usr/bin/sample`, never bare `sample`** (a shadowing Python script on PATH can masquerade as `sample`).
11. **Keep claims at their evidence level** (above). Write "not verified" explicitly when it is true.
12. **Record in-game gate verdicts** in the `mods.yaml` entry (`# in game YYYY-MM-DD: …` + `status`). Never mark a mod `installed` on inference alone.
13. **Do not widen scope.** A one-line row fix stays a row fix; a diagnostic probe is removed when its gate closes.
14. **Batch verification**: `cargo check` while editing TUI code, one full `cargo test --release` at the end — per-edit full release test loops caused a timeout.
15. **Reports are claims, not evidence.** Re-run the acceptance command, read the artifact, look for what the report omits. Paste acceptance output verbatim, including failures.
16. **Fail closed.** No trap stubs, no faked `verified`, no `SKIP` counted as PASS.
17. **Snapshot before touching the game folder, archive instead of delete, check after a launch.** `python3 tools/macwall_state.py status` lists what changed since HEAD, classified `expected` vs `unexpected`; unused things are moved to `out/dead-archive/` (compressed when large), never deleted, so a cleanup stays restorable.
---

## 1. Executive summary

**What was ported.** Cyberpunk 2077 2.5.0 (Epic, macOS arm64) now runs a full modded stack: RED4ext loader 1.29.1 plus an Epic address database (831 entries, 354 verified anchors), **TweakXL 1.11.4**, **ArchiveXL 1.27.4** (macOS port, `porting/archivexl/`), **Codeware 1.21.2**, **CET 1.38.1**, **Mod Settings 0.2.30**, **MacWall Gateway 1.5.1**, **RedData 0.11.1** (JSON/UUID dependency framework ported from upstream source, `porting/reddata/`) and **RedFileSystem 0.16.1** (file-I/O dependency framework ported from upstream source, `porting/redfilesystem/`) — eight frameworks, 0 attach failures, main menu in ~8 s. On top of it: 61 manifest entries — **58 `installed`** (56 mods + the 2 dependency framework plugins `red_data` and `red_file_system`), including the first 15 Deceptious-family mods (confirmed working in game 2026-12-19), `icy_frost` (admitted via the generic `pick:` FOMOD key), `auto_drive_unleashed` and `hud_painter` (confirmed in game 2026-12-19), `limited_hud` (confirmed in game 2026-12-22), and `cyberware_ex` 1.5.6 / `equipment_ex` 1.2.9 (upgrades 1.7.0 / 1.3.1 available and held for the framework bump; both count as installed and the console keeps proposing the upgrades); **0 `staged`**; **3 `deferred`** (`in_world_navigation` native-payload port, `native_interactions` framework bump, `realistic_map_4k` map flicker/stutter on this build — archive kept aside). The TUI hides the 2 dependency frameworks and presents 59 mods: 56 installed + 3 deferred — plus a plugin-less Input Loader port, the **MACWALL-TUI** terminal console (`tui/`, binary `macwall-tui`) with a read-only Nexus browser, and a static toolchain that catches most classes of failure without launching the game. 37 of the 43 installed mods run with their own files untouched.

**What it took, in one sentence.** It took replacing every embedded Steam RVA across three independent address spaces with Epic equivalents derived statically and proven at boot, fixing Windows-declared ABI shapes at the call boundary (structs vs. `(ptr, len)`, arg counts, virtual vs. hardcoded offsets), building a manifest-gated admission pipeline that demands positive boot evidence for every change, and a native guard host (MacWall Gateway) that contains macOS-only ink crashes plus a watchdog to tell a hang from a backgrounded game.

**Headline numbers:** 14 distinct crash→cause→fix cycles for the Codeware+CET campaign alone, across ~25–30 game launches at 60–100 s each (`docs/JOURNEY.md`); address rows corrected across the DB and the plugin-baked tables (`data/db_corrections.json`, the plugin READMEs) — `CRTTISystem_Get`, `Handle_ctor`, `CScriptedDataEnvironment::~`, `FactoryIndex_LoadFactoryAsync`, `ISerializable_sub_C0`, `TTypedClass_IsEqual`, `TweakDB_Init`, `AsyncSpawnFromLocal` ×2, `AttachWidgetTree`, `AppearanceChangeSystem_ChangeAppearance2`, CET `ScriptBinderLoad`, `OpcodeHandlers` — with two DB candidates and two compat rules **declined** with evidence on the record; 26 SDK audio/ink rows found unpatched in both working frameworks (24 derived, 2 fail-closed); 3 MacWall ink guards (a 4th diagnostic guard retired); 61 manifest entries (58 installed — 56 mods + 2 dependency framework plugins; 0 staged; 3 deferred — `in_world_navigation`, `native_interactions`, `realistic_map_4k`; TUI presents 46 mods: 43 installed / 3 deferred).

---

## 2. Stack layers and what each layer costs

| layer | what tends to break on macOS | how it was caught |
|---|---|---|
| **Loader** (RED4ext 1.29.1) | DB UUID/version gate; `UsesLoaderAddresses` semantics (DB-present-unverified counts, absent-from-DB passes but resolves 0); stale installed DB after a repo rebuild; legacy `inkguard` double-detour | `verify.sh`, `red4ext_plugin_check`, `classify_boot` (`plugins ≥ 6`, attach failures 0), `hookstats.json` |
| **Address DB** (`data/epic25_db.json`) | Steam RVAs left in place; "exact function start" that is the wrong function; unverified-but-used rows; forgetting to copy the rebuilt DB into the game | `table_lint` (steam-residual / not-a-function-start), `hook_preflight`, `db_fix.py` dry run, `verify.sh` entry/verified counts |
| **SDK / ABI headers** | Windows-declared signatures (`const CString&`, `IType::FromString` taking `(ptr, len)` on macOS); wrong enum ordinals; missing `ClassDefinition` instantiations; `__declspec`-style assumptions | compile-time + `plugin_loadcheck` layer 1; runtime: symbolized crash + `launch_check --sample-after` sampling |
| **Script compiler** (`scc`) + blob | duplicate staging roots; stale cache; cross-file `@wrapMethod` of a mod-added method; forgetting a recompile after removing a script mod | `scc` output ("Output successfully saved"), `tweak_lint`, blobs grepped for the mod's symbols |
| **Frameworks** (TweakXL, ArchiveXL, Codeware, CET, Mod Settings) | baked Steam tables in each plugin; framework-specific ABI; provisioning differences (scripts must be compiled, not `scripts->Add`ed); feature gaps (CET natives, `GameOptions`) | `table_lint` per dylib, `plugin_triage`, `preflight`, boot logs with per-plugin markers, in-game probes |
| **Mods** (61 entries) | archive-only = zero risk; redscript hangs on missing methods; YAML schema mismatches; native `.dll` payloads that cannot load; behavioural overlaps | `macwall_admit` gates; `tweak_lint`; static scan of `@wrapMethod`/`@replaceMethod` collisions; in-game gates in `mods.yaml` |
| **Tooling** | tools that cannot see the failure (prologue coverage 0/217, `dlopen` layer 2, biased holdout); tools that lie by omitting their own failures | mutation tests (`table_lint` 1 injected row → exactly 1 FAIL), blind re-derivation, `--self-test`, re-running acceptance commands |
| **Native guard host** (MacWall Gateway) | guard ABI wrong → startup SIGBUS; guard too eager → drops events; guard bug in diagnostics → SIGABRT; stale-object root cause unknown | `hookstats.json` (`installed`, `hits`, `skips`), `[mw]` stdout lines, heartbeat/watchdog line, `freeze_sampler.sh` |
| **Console / UI** (`macwall-tui`) | stale launch state; truncated launch logs; tests pinning volatile fixture values | live process revalidation, per-session logs, tests that derive from rendered rows |
| **OS** | App Nap / background throttling; Game Mode; synchronous CGEventTap; keyboard remappers; hijacked keys (F11) | WindowServer unified log, `NSProcessInfo` activity assertion, `frontmost=` in the watchdog line, third-party tap checkers |

---

## 3. Framework-by-framework learnings

### 3.1 RED4ext loader, SDK, address DB

- **The "111 anchors" premise was false and cost the first third of the campaign.** The plan said standard Codeware needed 111 DB anchors verified to pass a loader gate. `nm`/`strings` on the dylib showed **no** reference to `RED4ext_ResolveAddress` or the addresses file; the vendored loader's `PluginRequirements::UsesLoaderAddresses` skips the DB check for such plugins. The gate rule (read from loader source): only **DB-present, unverified** hashes count; a hash absent from the DB passes the gate but resolves to `0`. Codeware carries its own 139-row `MacRows` table, the SDK `macOSAddressTable` (107 rows), `MacSupport.cpp` `g_pools` (35 rows), `OpcodeHandlers`, `CStack_vtbl`, `ResourceDepot`, `Memory_Vault` constants. **Rule: read the loader source and `nm` the plugin before building a plan.**
- **Three address spaces, three mechanisms.** (1) the loader DB (`seg:offset`, verified-gated); (2) plugin-baked `MacGameBase + SteamRVA` tables; (3) CET's overlay/`MacVault`. Fixing one does nothing for the others — enumerate all tables for every plugin.
- **Every failure was a Steam RVA left in place, and each surfaced only at runtime.** 14 cycles; representative anchors: `CRTTISystem_Get = 1:0x19ea214` (not the containing `0x10b3b18`/`0x10b3cac`), `Handle_ctor = 1:0x195e724`, `CScriptedDataEnvironment::~ = 1:0x1a51374`, `FactoryIndex_LoadFactoryAsync = 1:0x3ac8044`, `ISerializable_sub_C0 = 1:0x19e70ac`, CET `ScriptBinderLoad = 0x1A484E4`, `OpcodeHandlers = 0x9A66A10`.
- **"Exact `LC_FUNCTION_STARTS` start" ≠ "right function".** Twice a row pointed at a valid start that was the wrong twin: `InkWidgetLibrary_AsyncSpawnFromLocal` (rows 118698863 / 2342073570) at `1:0x4cfbd84` — an identical lookup with **no callers** — instead of the live `1:0x4cfbc58`; and `InkLayer_AttachWidgetTree` (2050958960) at `1:0x4c69904` instead of `1:0x4c6e798`. Detection: enumerate callers and count hits; two byte-identical 1688-byte functions differed in **one instruction** (`+0x70` animationProcessor vs `+0x90` layerProxy as the controller owner).
- **Corrections go through `tools/db_fix.py` + `data/db_corrections.json`**: refuses a moved value, evidence-checked, declined items stay on the record (`InkSpawner_FinishAsyncSpawn 2698985195` still points at the never-called twin `0x4aee2c0`, declined because repointing it hooks a live function and needs its own boot test; `Memory_PoolScript_vtbl 2:0x581b78` declined as an unverified hypothesis).
- **Sync the installed DB.** `db_fix.py --install` only copies when it applies a change; when nothing is left to correct, copy `data/epic25_db.json` to `<game>/red4ext/bin/x64/cyberpunk2077_addresses.json` by hand. Forgetting the copy cost two boots; not syncing left ArchiveXL hooked to the dead twin next to Codeware.
- **Derivation pipeline (no Steam binary exists here):** unique string → ADRP/ADD xref → exact function start; call graph; RTTI/vtable slots; per-cluster deltas; validate exact `LC_FUNCTION_STARTS` size ≥ 16 (the procedure and its static-tool limits are in `docs/WINDOWS_TO_MACOS_PORTING.md`; verified anchors in `docs/ANCHORS.md`). Also: `1:0x…` and `3:0x…` rows are different segments — don't store `__DATA` as code.
- **Boot verification:** `classify_boot.py` PASS = `rc==143` ∧ plugins ≥ expected (6) ∧ `could not be attached` failures == 0 ∧ no crash markers ∧ no fatal exception in the `.ips` ∧ required plugins present. The old fixed 60–70 s kill harness is **not** a pass criterion (`launch_check.py` passes only when the requested stage is reached; the main menu is proven by CET's "LuaVM: initialization finished!"). `rc=133` = SIGTRAP/assert, `rc=134` = SIGABRT.
- **Never overwrite the vanilla script blob.** Launch scripts pass `--scriptsBlobPath=r6/cache/modded/final.redscripts`. `r6/scripts/zz_nightcity_plugins/{ArchiveXL,Codeware,TweakXL}` is where the framework scripts compiled into the blob live — **no repo tool writes it; never delete it.**
- **Staging hygiene:** a duplicate `r6/scripts/zz_epic_tweakxl` makes `scc` compile the wrong tree. `compat_rules.json` `script-staging.single-root` reports it.

### 3.2 TweakXL

- **`attachmentSlot` must NOT be renamed to `weaponAttachmentSlotID`.** RTTI declares `weaponAttachmentSlotID` on `WeaponSlotHitPrereqCondition`, but TweakXL validates an appended record against **its own** reflection (`ExtraFlats`/`InheritanceMap`), which rejects that field: 4 `[ERROR] Unknown property weaponAttachmentSlotID`. Working fix: `$props: AutoFlats` on the `!append` node and `attachmentSlot: TweakDBID("AttachmentSlots.…")`; verified **0 ERROR / 0 WARN**. The rule is preserved as `declined` in `data/compat_rules.json` so a future reconcile cannot re-break the YAML.
- **`tweak_lint.py` reads TweakXL's own `ExtraFlats.yaml`.** The 51 property FAILs that once reverted a Dark Future trial were a checker gap, not mod errors (0 after the read was added). Run `tweak_lint` **before** staging; require TweakXL 0 ERROR / 0 WARN after boot.
- TweakXL is the provider for cross-mod refs: Extra Iconics' 7 unresolved refs are supplied only by Trigger Mode Control 3.0.4 → **stage TMC first**.

### 3.3 ArchiveXL

- **`.xl` is loaded by file extension from the config dirs, by content — never paired to an `.archive` by stem** (`ExtensionLoader.cpp:81-88`, `ArchiveService.cpp:102-108`). The `.xl`-has-base rule is **declined** in `compat_rules.json`; Dark Future's Windows payload proves it (four `.xl` files with no same-stem `.archive`). Do not "fix" stem mismatches.
- Archives + `.xl` go to `<game>/archive/Mac/mod/`. Calling `ArchiveXL::RegisterArchive` directly during post-load traps on 2.5 → macOS does not call it; archives load from the folder.
- **SDK enum drift: `ArchiveScope::Mod` is 4 in the fentz26 SDK, 6 in the 2.5 engine (silent zero-`.xl` boot).** `ExtensionLoader` discovers configs from depot groups whose `scope == Mod`; with the rebuilt 2.5 ArchiveXL the log still said `All archive extensions loaded.` but printed zero `Loading "*.xl"` lines and `[Localization] No translations to merge`, `[Journal] No entries to merge`, `[FactoryIndex] No factories to load` while `archive/Mac/mod` held 31 `.xl` files. `ARCHIVEXL_DEPOT_TRACE=1` showed the real group (`scope=6 basePath=".../archive/mac/mod/"`), matching the other two SDKs (`Mod = 6` vs fentz26's stale `Mod = 4`). Fix in the tracked ArchiveXL diff: `App::ModArchiveScope = static_cast<Red::ArchiveScope>(6)` drives discovery/filtering (`ExtensionLoader.cpp`) and group stamping (`ArchiveService.cpp`), so no SDK header change is needed. Boot `framework_audit_final` (2026-12-19) then loaded 31 `.xl` files (`Weeee.archive.xl`, etc.), merged voiceover/text/subtitle/journal resources and loaded 2 factories; 8 plugins, 0 attach failures. **A loaded `.xl` config is not the same as its feature running:** streaming-block merging is ON by default (14 block mods' world content; `ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out), and Weeee's wall and glass are hidden — confirmed in game.
- **Audit notes (2026-12-19):** `Raw::QuestsSystem::ForceStartNode` is written with the MSVC slot `0x240`; ArchiveXL's `Core::RawVFunc` adds `+8` on macOS (`lib/Core/Raw.hpp`), so the live call is `+0x248` and the source needs no change (the audit claim that it did was a false positive; `JournalManager`'s Windows-only RawVFuncs are excluded on macOS). `Raw::InkSpawner` hooks are skipped when Codeware ≥1.14 is present; Codeware 1.21.2 owns the spawn path, and the DB's `2698985195` never-called twin is deliberate (`data/db_corrections.json`), so the 2.5 `InkSpawningContext` layout gap is masked. `WorldWidgetLimitPatch` remains Windows-only (logged WARN).
- **Save-load crash root cause (proven): the dummy-node swap.** The port's node deletion swapped a dummy `worldStaticMeshNode` into the setup of a cooked mesh node (Weeee #1390 `test_glass_megabuilding`, innerNodeIndex 495); the cooked-mesh instance read the dummy's `meshAppearance` CName ("default", FNV1a64 `0xebada5168620c5fe`) as a pointer → SIGSEGV at `Cyberpunk2077+0x49d03bc`. **Not RegisterSpots** (the crash recurred with it off) and **streaming blocks were never the cause**. Fix: never swap nodes for cooked/instanced types — `HideNodeSetup` (setup scale 0, Z −2000), `HideCookedMeshInnerNode` (clears the inner record's mesh path; the engine skips attaching), `HideInstancedMeshInnerNode` (zeroes the per-instance RenderProxyTransform scales via transformRanges). Weeee's wall and glass are hidden; confirmed in game.
- **The macOS ArchiveXL log writer did not flush INFO lines** — "no patch line in the log" after a crash proved nothing; it now flushes INFO/DEBUG lines.
- **The stable-run A/B ladder was invalid** because the "stable" runs never loaded into the world; a menu boot cannot clear a save-load path — capture stderr and drive Continue to reproduce.
- **Equipment-EX wardrobe freeze (proven): same-thread self-deadlock.** The game write-locks the owner's `gameAttachmentSlots` byte lock (`+0x100`) and, while holding it, calls `GetSuffixes`; ArchiveXL's inner-sleeves check (`IsVisualTagActive` → `FindSlotData`) waited on that lock forever. Only inner-torso families with the inner-sleeves suffix froze. Fix: `SlotsReadGuard` try-acquires a reader without waiting; if write-locked, skip the check and keep the game's suffix (log line `[axl] visual-tag check skipped`). Confirmed in game.
- **Still fail-closed OFF (unverified 2.5 layouts; installed consumers: Dark Future's 12 and They Will Remember's 18 quest phases are not merged; the effect in play is not confirmed):** QuestPhase (`ARCHIVEXL_MAC_QUESTPHASE=1`) and `AIWorkspotManager::RegisterSpots` (`ARCHIVEXL_MAC_SPOTS_HOOK=1`). Bisect gates: `ARCHIVEXL_MAC_NO_EXTENSIONS`, `ARCHIVEXL_MAC_NO_SECTOR_HOOK`; the sector PostLoad hook is proven innocent and stays on.
- **Never install a dylib while the game runs — and if you did, `rm` + copy fresh, do not `cp` over the file.** Overwriting a mapped, code-signed dylib in place poisons its cached pages: the kernel then SIGKILLs any process that pages them in (`Code Signature Invalid`), which killed the next two game launches inside `dyld` at plugin load — and even a `cmp` reading the file. `shasum`/`codesign --verify` pass because they never page in executable pages, so they cannot detect the taint. The cure is `rm` the installed file (new inode) then copy anew. The "game not running" check is a golden rule, not a formality: a user launching mid-install is invisible unless you `pgrep` immediately before every copy.
- ArchiveXL resolves hashes from the installed DB: after the `AsyncSpawnFromLocal` row was fixed in the repo, ArchiveXL still hooked the dead twin until the DB was synced.
- **Wrong-arity target (new-game customization crash).** Hash `386815609` (`AppearanceChangeSystem_ChangeAppearance2`) pointed at its internal 3-argument helper `1:0x3b4add0` instead of the public 8-argument `1:0x3b4a654`, so ArchiveXL installed its 8-arg `OnChangeAppearances` observer on a 3-arg function; `x3`/`x4` leftovers were read as descriptor ranges and the first descriptor was null → SIGSEGV at `0x0` during new-game character creation. **A signature mismatch can install cleanly and only fault on one code path.**
- Upstream kit features **skipped** here and worth revisiting: `WorldWidgetLimitPatch` (an arm64 one-instruction code patch done with `VM_PROT_COPY`).
- **Weeee wall remnants (wrong `StreamingSector_PostLoad` address + 2.5 sector layout).** Hash `3972601611` pointed at `1:0x4aaae38` (a resource PostLoad-style helper, size `0x23c`) instead of the Epic 2.5 `worldStreamingSector::PostLoad` at `1:0x4aaa3d0` (size `0x2c4`: `externInplaceResource` `+0xC8`, `localInplaceResource` `+0xA8`, node buffer `+0x40`, listener tail; RTTI `worldStreamingSector` 232 / `worldCompiledSector` 104). ArchiveXL 1.27.4 installed the wrong-address hook (hookstats `2847` hits) while its log had zero `[WorldStreaming]` lines: Weeee's `.xl` `streaming.sectors` deletions never ran, so the archive's streaming block/chute loaded but the wall/glass nodes in `exterior_-12_10_0_1` (index 1390, `worldCookedStaticMeshNode`) and `interior_-23_20_1_1` (index 1294, `worldInstancedMeshNode`) remained. The vendored ArchiveXL SDK is also pre-2.5: nodes were read from old `StreamingSectorNodeBuffer` (`+0x68` vs 2.5 `CompiledSector.nodes` `+0x70`) and old `nodeIndex` (`+0x78` vs 2.5 v68 bits 0..18 at `+0x70`), and `worldInstancedMeshNode` used the old `worldTransformsBuffer` (2.5 is `worldCookedNode` + `cookedWorldTransformsBuffer`, size 152). Fix: `data/db_corrections.json` row `3972601611 -> 1:0x4aaa3d0`; `porting/archivexl` adds the 2.5 layout plus RTTI validation in `PatchSector`, hides cooked/instanced nodes via setup/inner-record/instance transforms (`HideNodeSetup`, `HideCookedMeshInnerNode`, `HideInstancedMeshInnerNode`), enables streaming-block merging by default, and fails closed on collision/instanced element edits. Weeee's wall and glass are hidden — confirmed in game.
- **Bald male V (wrong SDK layout, no crash, no log line).** `entISkinTargetComponent` was 8 bytes short in the 2.5 SDK branch, so every skinned component field was read and written 8 bytes low and a colour name replaced the hair's mesh path (`porting/archivexl/README.md`). What found it, in order: a launch without plugins, the extension switch (`ARCHIVEXL_MAC_NO_EXTENSIONS`), then one diagnostic build with a switch per hook that logged old and new values as hashes. What would have found it at build time: comparing `offsetof` with the game's RTTI, now `tools/layout_audit.py`. The offsets in the SDK's comments were right; the compiled ones were not, so reading the header is not a check.
- **ArchiveXL 2.5 build requires the 2.5 SDK and `-DRED4EXT_GAME_VERSION_25`.** The vendored 2.3.1 SDK's
  `Callback<void (*)()>` is 40 bytes (32-byte inline buffer) while 2.5's is 72 bytes (64-byte buffer). A
  rebuilt dylib without the define passes a short callback by value to `CRTTISystem::AddRegisterCallback` and
  corrupts callee-saved registers → `EXC_BAD_ACCESS` in `Core::Application::Bootstrap` during plugin load
  (`QueuePendingRegisterCallbacks` ← `Support::RedLibProvider::OnBootstrap`). Build against
  `upstream/sdk-macos-fentz26` with `-DCMAKE_CXX_FLAGS="-DRED4EXT_GAME_VERSION_25"`; verified 2026-12-19:
  rebuilt ArchiveXL boots to menu with 8 plugins, 0 attach failures, and `hookstats` shows the corrected
  `StreamingSector_PostLoad` row at `image_offset 0x4aaa3d0` installed with hits.

### 3.4 Codeware

- Rebuilt from source (1.21.2) with every Epic row; the standard build does **not** use the loader DB.
- **Incomplete vault — only four pools (R23).** Codeware's macOS `MacSupport.cpp` vault registered
  `PoolRTTI`, `PoolRTTIFunction`, `PoolRTTIProperty`, `PoolScript` but not `PoolEngine` /
  `PoolRefCount` / `PoolDefault`, so any Codeware C++ path allocating through
  `Memory::DefaultAllocator` got a null pool lookup and faulted at `+0x10`. First symptom: HUD
  Painter's preset "Activate" → `ResourceTokenWrapper::RegisterCallback` →
  `Allocator<PoolDefault>::Alloc` (`[crash] signal=11 code=2 addr=0x10`, `Codeware.dylib+0x77d58`).
  Fixed by adding the three pool rows from Mod Settings' `MacVault` (the same Epic 2.5.0 rows as
  R42c, taken from ArchiveXL R22) — the same bug class as the Mod Settings "Boot B3
  FlightSettings::SetVector3 → HashMap::Reserve" crash.
- **Raw input: read the buffer through its virtual `GetInputs()` (vtable `+0x10`), not the hardcoded `buffer+8` DynArray.** The hook (`InkSystem_ProcessInputEvents`, `0x4c13cb8`) was installed and fired 8860 times, and the key-activity flag was set — the break was downstream (dispatch). Upstream's macOS diff had the same `GetInputs()` fix with the comment "use it instead of assuming the array's offset in the buffer object". After the fix, `Input/Key` callbacks fire on keyboard (`IK_T`) and pad (`IK_Pad_DigitDown`) — confirmed in game with a temporary probe, then the probe was removed.
- **Spawn path:** the game's `:Controller`-split handling (`Item:Controller` spawn syntax) is behind flag `0x9af3888`, always 0 in 2.5.0. Codeware splits names itself — which requires `CName::ToString` text (see next bullet).
- **Resource-baked CNames have no text on macOS.** CNames that come from resource files are not in the name pool, so `AtelierStoreItem:…` etc. never split and HUD Painter's `PatchTheme` `NameToString(propertyPath)` misses `MainColors.*` keys at boot. Fix: `Data/MacNames.txt` + `EnsureMacNames()` (called from `ScriptingService::MacStartServices` before services/resources load, and kept at the spawn hooks as safety) registers each name via `CNamePool::Add`; `tools/gen_mac_names.py` scans installed `.archive`s (needs a Kraken library, e.g. NightCity Console.app's `libkraken.dylib`) and appends the tracked `MacExtraNames.txt` (94 `MainColors.*` keys from HUD Painter's DEFAULT.json), so a rerun does not drop them. Boot proof before the extra names: "13 name(s) from MacNames.txt, 7 had no text before, 13 resolve now". **Re-run `gen_mac_names.py` after admitting any mod with an archive.**
- **ScriptableService state was never restored (changed 2026-12-19).** `ScriptableServiceContainer::LoadState()` ran in the constructor, which the Mac lifecycle calls at native-registration time before script classes exist (`LoadState: read 32 services ... (0 not null)`), so every service was recreated and `OnLoad` ran fresh (no `OnReload`) and persisted fields were lost — e.g. `HudPainter.HudPainterStorage.activePreset` always reset to `DEFAULT`. Fix: load once at the start of `OnInitializeScripts()`, after the script classes are registered; restored services are reused and still get `OnLoad`.
- **Async spawn controller carry-over** was implemented on a hypothesis (the request loses the stripped controller suffix), then the trace showed requests keep the full name and the real bug was the dead-twin row — so the carry-over map was **removed** unused. Lesson: build the probe, prove or kill the hypothesis, delete the dead code.
- **`inkComponent` root-handle resync** (upstream RefCnt A/B double-count fix) was evaluated in the Codeware port and **never fired on this build** — it was dropped rather than shipped inert. A plausible, upstream-proven fix can be inert on your build: check for its log line before claiming victory.
- Upstream `inkWorldLayer` is `0x1B0` on macOS vs SDK `0x1B8` — `inkSystem.GetWorldWidgets` is disabled upstream; no installed mod calls it. Upstream `TriggerEvent` was verified fine on Epic 2.5 (`1:0x4b0532c` is a real out-of-line function).
- **`CGameEngine::Get()` stayed null when the InitEngine hook did not hit (2026-12-19 audit).** `CBaseEngine_InitEngine` (`0x3fb3694`) is installed (Codeware `codeware_chain_stub_4`) but can have 0 hits while `LoadGatheredResources` (`0x3fb4284`, stub_5) fires. `MacEngine.cpp` now records `s_engineSlot` from `OnLoadGatheredResources(aEngine)` as well as `OnInitEngine`, using the same `CBaseEngine&`; `CGameEngine::Get()` is populated after `LoadGatheredResources` even if the InitEngine hook missed. Stale constants corrected: `MacSupport.cpp` opcode-handler table `0x10908B798 -> 0x9A66A10`, `MacEngine.hpp` comment `0x3D9E494 -> 0x3FB3694`, `hook-offsets.txt` `0x4cfbd84 -> 0x4cfbc58`.
- **`hookstats.json` is capped at 128 entries and a node below the head of a shared target can read 0 hits on its own counter (2026-12-19 audit).** `NativeHook.cpp` writes `HookInfo infos[128]` and `CopyHookStats` stops at the cap; a hook attached to an existing target site sits below the head node and can read 0 on its own counter (observed at `0x1a287f0`: ArchiveXL hash `3998356057` 0 hits while the outer Codeware chain stub fired 163696 times). The 128-entry file therefore omits `Codeware:codeware_chain_stub_36` (`PlayerSpawnedHook`, target `0x4ae33d8`, site shared with CET's earlier hook) while `MacHooks::LogInstalled` prints no failure. **Absence from `hookstats.json` is not proof a hook was not attached;** verify feature paths in game or with a loader/hook probe. Also `Codeware:codeware_chain_stub_4` reads 0 hits while `LoadGatheredResources` stub_5 fires 1.

### 3.5 CET (Cyber Engine Tweaks)

- Built from source. Fix every Steam constant: `MacAddresses.hpp` `ScriptBinderLoad 0x1113E44 → 0x1A484E4` (Epic skipped it, so `LuaVM::Initialize` never ran → `lua_checkstack(NULL)`), `MacVault.cpp` `g_pools` (35 rows), `OpcodeHandlers 0x9A5C940 → 0x9A66A10`, `CStack_vtbl`, `ResourceDepot`, `CGameEngine` data rows.
- **Version strings matter.** A placeholder `v1.0.0` made Immersive First Person pick the pre-1.14 `Observe` argument order (free look silently broke) and would make `requireCET("1.38.1")` fail. Source was `v1.38.1 + 11 commits`; retagged `v1.38.1` and rebuilt. After a rebuild, verify `IFP logs CET=v1.38.1`.
- **Rebuild trap:** `cmake <dir>` (reconfigure) regenerates `sdk-overlay/RED4ext/Relocation-inl.hpp` with **Steam rows**. Always rewrite the generated overlay with the Epic rows (expects "30 rows rewritten") before `cmake --build`. Skipping it produced 12 `Attach failed error=-2` and SIGBUS at 3 s. A plain `cmake --build` without reconfigure does not need it.
- **Metal overlay gaps:** the ImGui Metal backend had no `GetClipboardTextFn`/`SetClipboardTextFn` and never set `ConfigMacOSXBehaviors`, so Cmd+V/C/X/A did nothing. Fixed with NSPasteboard callbacks (`porting/cet/clipboard.patch`). The overlay key is backtick (`VK_OEM_3`); the shipped F11 value had been corrupted by a 15-significant-digit JSON truncation.
- **Lua API gaps (documented, do not work around blindly):** `Game.AddToInventory` no-ops (its native path resolves through the macOS-unreliable `CGameEngine::Get()->framework->gameInstance`); use `Game.GetTransactionSystem():GiveItemByTDBID(Game.GetPlayer(), TweakDBID("Items.X"), 1)` and `:GiveMoney(Game.GetPlayer(), amount, "money")`. `GetSingleton("PlayerSystem")` is the wrong name (`gamePlayerSystem`/`cpPlayerSystem`). TweakDBID names stay hash-only (no Oodle); `GameOptions` is inert (`CPatches_OptionsInit` gap).
- **Tracing:** CET `Log`/`LogChannel` hooks install but never receive script calls; plugin `sdk->logger` output never reaches `red4ext/logs`. Script-visible tracing came from Mod Settings' `MacTrace` (`[ms] …` on stdout) and `ModSettings.MacLog(text)`.
- **Audit notes (2026-12-19):** `macos/MacShims.cpp` `SharedTargetOwner` still holds the 2.3.1 RVAs `0x37CE05C`/`0xFFFCB8` instead of Epic `0x3566714`/`0x4AE33D8`; CET currently direct-attaches those targets because it loads before TweakXL/Codeware and `SharedTargetOwner` returns null, so the intended owner-chain deferral is bypassed (works today, latent if load order changes). `macos/MacEntry.cpp` `Query` still reports `1.38.0` while the tag/log/IFP report `1.38.1`. Rebuilding CET needs a fresh configure with the documented overlay-rewrite trap (the old build cache points at another repo path); both remain open follow-ups.

### 3.6 Mod Settings

The port's full notes (Windows→macOS substitutions, reconstructed headers, address tables, pad-capture mechanism, deployment) are in `porting/modsettings/README.md`. The cross-cutting lessons:

- **Link blocker:** nine `_tweakxl_*` flat-namespace imports; no installed image exports them; compiled in via `macos/MacVault.cpp` with its own vault id band (`0x7FFB0000`, CET uses `0x7FFA0000`).
- **Native RTTI needs explicit instantiation.** `RTTI_DEFINE_CLASS` / `RTTI_EXPAND_CLASS` only *describe* a type; without `template struct Red::ClassDefinition<T>;` / `Red::ClassExpansion<T>;` no static registrar is emitted and redscript traps on load. Plus a RedLib portability patch for `CClass::IsEqual(const void*, const void*, uint32_t)` / `Assign(void*, const void*)` on the macOS SDK. The plugin's `RuntimeSettingsVar` must model the game's standalone impl (`userSettings::Var`, vtable `2:0x19fb68`), not the 0x48 script wrapper.
- **`IType::FromString` ABI mismatch caused a ~95 s first tick.** The SDK declared the Windows `(void* inst, const CString&)`; the game's vtable+0x78 method on macOS takes `(void* inst, const char* text, uint32_t len)`. `x3` was garbage, so the game's FNV-1a loop hashed gigabytes. Fix at the call boundary (`MacTypeFromString.hpp`), used by every FromString call site. First tick 90–99 s → **3.1–3.5 s**; menu ~8 s.
- **Never call `prop->FromString` for an enum.** `EInputKey::FromString` SIGBUSes (and every mod-added enum did too). Resolve by `GetEnumByScriptName` → int32 if in `valueList`, else `EnumValueByName` (hashList/aliasList), else keep the script default.
- **`EConfigVarType` off-by-one:** an extra `String=3` shifted `Name` to 4; every keybinding was reported as `IntList` and spawned the wrong selector. Game order: `Bool=0, Int=1, Float=2, Name=3, IntList=4`.
- **macOS provisioning is not the Windows one.** RED4ext 1.29.1 does not run `scripts->Add`: stage all 16 `.reds` under `r6/scripts/mod_settings` and compile with `scc`. **Never put `packed.reds` in the plugin folder** — its presence makes the plugin delete `r6/scripts/mod_settings`. Archive + `.xl` go to `archive/Mac/mod`.
- **`Module.reds` generation matters to other mods.** Mods gate listener registration on `@if(ModuleExists("ModSettingsModule"))`. The staged `Module.reds` must be generated from `Module.reds.in`; without it Dark Future, TMC and TWR compiled their "not installed" branch and settings never reached them at runtime. **Every staging of Mod Settings' scripts must include `Module.reds`.**
- **Script-data dtor:** hash `3993832650` pointed at `1:0x3389d28` (a different virtual dtor) → `1:0x1a51374`. Codeware owns that hash through its cooperative chain, so **MacWall Gateway brokers it** (see `docs/MACWALL.md`). Mod Settings' own macOS dtor hook is **Windows-only** — re-enabling it processes the environment twice.
- **Bool toggles flipped 10–20 times per click** because on macOS one mouse release reaches `OnRelease` once per input action bound to the button (~20 actions: click, select, use_item, buy_perk, equip_item, world_map_menu_fast_travel …). Fix: `if !e.IsAction(n"click") { return false; }` plus unregister-before-register. Broken toggles had saved `mainSystemEnabled = false`, which is why Dark Future looked dead on an old save.
- **The packed `settingsSelectorBool` widget uses the custom `ModStngsSelectorControllerBool` subclass**, not the game's base `SettingsSelectorControllerBool` (runtime `[ms] script: bool init ModStngsSelectorControllerBool`). The custom subclass owns its Mod Settings body handlers; the base-class `@wrapMethod(SettingsSelectorControllerBool) OnInitialize` was removed because unregistering the native `OnLeft`/`OnRight` handlers there applied to every base-class row and broke Native Settings UI/vanilla Bool switches. The `Refresh`/`AcceptValue`/`Setup` wraps stay and forward via `wrappedMethod` when Mod Settings is inactive or the entry is not a `ModConfigVarBool`.
- **`updatePolicy`:** `IRuntimeVariable.cpp:70,104` defaults to `ConfirmationRequired`. Planned change to `Immediately` was **dropped** — Apply works and the policy is fine. Don't re-open it.
- **Pad keybinding capture.** The vanilla capture closure (`1:0x4b91e50`, hash `3729004759`) rewrites pad keys 136–141 to `IK_Escape` (cancel — the row silently reverts) and drops 142–155. A **gated** detour stores the pad key in `g_pendingPadKey`, swaps `*key = IK_Escape` / `*type = 2` so the vanilla carrier delivers, and exposes `ModSettings.ArmPadCapture()` / `TakePendingCaptureKey()`. **Queued delivery:** the first deploy lost the key because the detour cleared it before the closure returned — delivery is a mutex-guarded `DynArray::push_back` (queued, not a direct script call), so pending must survive until `TakePendingCaptureKey()` consumes it. Verified in game: D-pad, triggers, analog stick and face buttons all bind and save (`porting/modsettings/README.md` has the mechanism in full).

### 3.7 MacWall Gateway (the compatibility layer)

The gateway's reference (guards, broker, `macwall.ini`, state files, design principles) is `docs/MACWALL.md`; the layering rationale is § 0 of `docs/WINDOWS_TO_MACOS_PORTING.md`. The hard-won lessons:

- **Why a plugin was needed:** the wardrobe crash is native ink teardown (`InkLogicController_OnUninitialize` releasing a stale `ink::LayerProxy`). Guard/reorder, no-widget-teardown and skip-super **redscript** variants all still crashed. Only a native guard stops it — and one guard covers every mod that hits that path.
- **Guard ABI:** guard #1's real ABI is two arguments; **a one-argument detour clobbers `x1` and SIGBUSes at startup.** Skipping the whole helper leaves no lock held and no refcount unbalanced (statically proven) — a skip is a listener-registration leak, not a deadlock.
- **Guard #2's deadlock:** the TWR tab freeze was **cross-thread** — the main thread in `JobHandle_Wait` (`1:0x4aee9b0 → 1:0x4af2618`) waiting for a job that spins on the ink layer's byte lock at `x0+0x108` (`0x80` = taken; observed `0xb0`, 5139/5166 samples in the `wfe` loop). The bounded acquire plus the dead-byte fast path (a byte that is neither `0` nor `0x80` can never be released) turned a freeze into a ~0.5 s stall and then into no stall at all.
  **Open item (2026-12-19 audit):** later boots show the hook installed at `1:0x4c68084` with 0 hits / 0 timeouts in both `hookstats.json` and every `[mw] alive` line (including a 2878 s session with 17k dispatch hits); the deadlock path was not exercised or needs re-derivation, so guard #2's cover is currently unverified in the latest boots.
- **A guard that drops events is containment, not a fix:** Virtual Atelier stayed blank until the **root cause** (`AttachWidgetTree` wrong clone → controllers owned by the animation processor) was fixed in the DB; then skips fell to 0.
- **A guard bug of its own:** a new 12-qword dump called `ProbeReadable(base, 0x60)` into a 16-byte scratch (`mach_vm_read_overwrite` writes `aSize` bytes) → stack overflow, SIGABRT in `__stack_chk_fail`. Fixed with a 256-byte scratch and a size cap. **Diagnostics can crash harder than the bug they investigate.**
- **Watchdog + App Nap.** A reported "freeze" was not a bug in this toolkit: WindowServer's unified log showed keyboard focus moving to another app; the game backgrounded, its logging stopped, and the `usleep` sample was the unfocused-window throttle. Fix: an `NSProcessInfo` activity assertion held for process lifetime (`disable = no-nap` in `macwall.ini`). **The `frontmost` field is what distinguishes a real hang from a backgrounded game** — never diagnose a freeze from a sample taken while unfocused.
- **macOS-level input interference is real:** a synchronous KeyDown `CGEventTap` at ~45 ms — the exact profile the upstream `cp2077-macos-input-fix` documents as delaying/dropping input under Game Mode — delays or drops input; a keyboard remapper mapping backtick to a chord collides with the CET overlay key.
- The reported lag fits the "stale ink object" family (guards #1+#2 reached on objects with garbage fields). The underlying *why* is still unknown.


### 3.8 RedData (a dependency framework plugin port — the template for the next one)

RedData 0.11.1 (`rayshader/cp2077-red-data`, MIT) is a pure native-registration plugin (playbook class **d**): `Main(Load)` only calls `Red::TypeInfoRegistrar::RegisterDiscovered()` — no hooks, no address table of its own. Ported to arm64 in `porting/reddata/` (upstream source in gitignored `out/red-data-src`, tracked build recipe + RedLib copy).

- **No new anchors.** The only game addresses it reaches are SDK-inline hashes (`CRTTISystem_Get`, `CNamePool_*`, `CClass*Function_ctor`, `Handle_ctor`, Vault ops, …); all 354 verified Epic DB rows are emitted into `porting/reddata/macos/RedDataSdkRows.inc` (`tools/gen_tables.py --only sdk`) and spliced into the SDK's `macOSAddressTable` — the fork's baked table carries stale RVAs for another build. Same overlay pattern as Mod Settings.
- **Audit follow-up (2026-12-19):** both dependency tables were regenerated with `tools/gen_tables.py --only sdk --emit inc`; the only changed row was `3972601611 StreamingSector_PostLoad` `0x4aaae38 -> 0x4aaa3d0` in `porting/reddata/macos/RedDataSdkRows.inc` and `porting/redfilesystem/macos/RedFileSystemSdkRows.inc`. Neither plugin's source uses that row today; both dylibs were rebuilt/reinstalled anyway so the embedded tables match the repo.
- **Three build-side gotchas that each cost a boot:**
  1. **`RED4EXT_V1_RUNTIME_VERSION_LATEST` is the Windows filever 3.0.88.46235; the macOS loader detects the game as 2.5.0.0** and refuses the plugin ("incompatible with the current patch"). Declare the plugin runtime-independent (`RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT`, as Mod Settings does) — `porting/reddata/macos/RedDataMacCompat.hpp` force-includes that redefinition.
  2. **`RED4EXT_HEADER_ONLY` must be defined** (upstream's `option(RED4EXT_HEADER_ONLY ON)`): otherwise `CreateFileVer`/`CompareFileVer` are not inlined, `Query()` calls them through a lazy `dlopen` stub that resolves to null, and the loader dies with SIGSEGV at `Query+68`.
  3. **The nine `tweakxl_*` stand-ins** every Mac plugin carries (`MacVault.cpp` + `MacPools.inc`) must be compiled in; RedData takes the next free band (`0x7FF90000`, serializable +1<<56 after Mod Settings).
- **RedLib macOS fixes** (vendored in `porting/reddata/deps/RedLib`, pin `48cb21d4`): `<MacTypes.h>`'s global `Handle` typedef clashes with unqualified `Handle<T>` inside `namespace Red` → `using RED4ext::Handle;` in `Red/Alias.hpp`; `GetCurrentThreadId()` → a hash of `std::this_thread::get_id()`; `IsEqual` override must return `const bool` (clang checks the return type exactly); the fork's `ResourceLoader` has no `bank` member → empty handle under `__APPLE__`.
- **stduuid's `UUID_SYSTEM_GENERATOR` uses CFUUID on Apple** → link `-framework CoreFoundation`. simdjson links statically from Homebrew (5.4.1; the plugin uses the legacy `simdjson::dom` API).
- **Activation:** the zip's Windows DLL is dropped with `exclude:` on the `mods.yaml` entry; the built dylib is installed by `scripts/install_epic.sh` → `red4ext/plugins/RedData/RedData.dylib`; `macwall_admit --apply red_data` stages the reds and compiles with `scc`; status flipped to `installed` only after the in-game probe.
- **Verification channel:** `FTLog` is not captured on this setup — a probe can call `ModSettings.MacLog(text)` (script-callable, prints `[ms] script: <text>` on stdout) to get an observable line in the launch log. The throwaway probe (`@wrapMethod(SingleplayerMenuGameController) OnInitialize`) called `RedData.Json.ParseJson`, `JsonObject.GetKeyInt64`, `ToString`, `UUID.Generate`, `UUID.ToString` at the main menu and printed `{"n":42,"hello":"world"} n=42 uuid=27ed8cca-…`; then it was deleted and the cache recompiled. 7 frameworks, 0 attach failures, menu in 8 s.

### 3.9 RedFileSystem (a dependency framework plugin with a job queue)

RedFileSystem 0.16.1 (`rayshader/cp2077-red-filesystem`, MIT) is class **(d)** native registration plus a baked address table: `Main(Load)` calls `Red::TypeInfoRegistrar::RegisterDiscovered()` then `FileSystem::load()`, registering `FileSystem`/`FileSystemStorage`/`File`/`AsyncFile`, `FilePromise` and 2 enums. No hooks, and its file I/O is plain `std::filesystem`/iostreams — no game file-system internals. Ported in `porting/redfilesystem/` (upstream source in gitignored `out/red-fs-src`).

- **Zero new DB anchors, one Mac-only row.** The overlay (`RedFileSystemSdkRows.inc`, 355 rows) is the 354 verified DB rows plus the **Mac-only** `MacJobSetLocalThreadParam` `0xC0DE0010 -> 0x4b00104` (from the Codeware/CET Epic overlay, `porting/redfilesystem/macos/MacSdkExtras.json`, `tools/gen_tables.py --extra`). That single row is what `JobQueue`/`AsyncFile` needs. The earlier "needs Epic anchors for game file-system internals" note was wrong.
- **The hidden-visibility interposition trap** (cost: a crash on the first `AsyncFile` call). The header-only SDK's `Resolve` keeps weak statics (`…UniversalRelocBase7ResolveEjE17macOSAddressTable` / `…E9imageBase`). Exported, they are interposed at load by the first-loaded plugin's copy (TweakXL): the plugin then resolves through *TweakXL's* older table, `Resolve(0x6eff1bd2)` (JobInternalHandle_Acquire) returns 0 → SIGSEGV in `JobQueue::JobQueue`. Fix: `CXX_VISIBILITY_PRESET hidden` + `VISIBILITY_INLINES_HIDDEN ON`; the entry points stay exported via `RED4EXT_C_EXPORT`. RedData's CMakeLists got the same setting and was rebuilt + re-verified in the final probe boot.
- **RedLib `GetFunction(CName)` fallback** (shared `porting/reddata/deps/RedLib`): falls back to `CRTTISystem::funcs` (the CName-keyed map at `CRTTISystem+0xA0`) when the game's `GetFunction` returns null. On macOS 2.5 it can miss a native global that is present in the map (the same miss Codeware works around in `MacPublishGlobal`), which made `RedData::IsDetected()` false and broke `File.WriteJson`/`ReadAsJson` (`jsonWrote=false`). With the fallback, JSON round-trips.
- **Three source patches** (`#if defined(__APPLE__)` in `FileSystem.cpp`; `Utils.h` tolower casts): `get_game_path()` — `dladdr` on the plugin function, ascend 4 parent paths (`…/red4ext/plugins/RedFileSystem/RedFileSystem.dylib` → game root); `detect_mo2()` — false (no MO2 `usvfs_x64.dll` on macOS); `get_error_message()` — `std::error_code(errno, std::generic_category()).message()` instead of `strerror_s`.
- **Storage rules:** `GetStorage("<Name>")` needs `[A-Za-z]{3,24}`, `shared` is rejected, and a name is accessible once per session (a second call revokes it permanently); files land under `<game>/r6/storages/<Name>/` (`shared` → `r6/storages/shared/`). Path traversal returns `FileSystemStatus.Denied` (probe: `Exists("../redfs_escape.txt")` → `Denied`).
- **Verified:** sync probe `[RedFSProbe] wrote=true back=redfs-probe-ok … jsonWrote=true json={"hello":"world","n":42} traversalDenied=true`; async write → `FilePromise` callback → async read → callback `[RedFSAsyncProbe] asyncText=async-ok exists=true`; final boot on the hidden-visibility artifacts `[RedFSFinalProbe] wrote=true back=final-ok deleted=true jsonWrote=true json={"k":1} jsonDeleted=true`. 8 frameworks, 0 attach failures (`red4ext/logs/redfilesystem-*.log`: "RedFileSystem has been enabled." / "Access to shared storage has been granted."). Probe scripts, storage test files and `r6/storages` removed; cache recompiled.
- **A false alarm worth knowing:** the `Large tick time detected 29.5-29.6 s` on two later boots was the Epic platform login timeout (`Failed to log in, invalid auth` then `Updating Platform SDK Config, Time: 29.6`), not the plugins; baseline first tick is ~3.1 s.

### 3.10 HUD Painter (a redscript+archive mod riding the two dependency frameworks)

HUD Painter 1.4.1 (`hud_painter`, Nexus 14935) is the first mod to exercise the two dependency framework plugins (RedData and RedFileSystem) end to end. Admitted and staged 2026-12-19; the in-game gate was confirmed the same day, so the status is `installed`.

- **Admission:** `macwall_admit --apply hud_painter` **PASS** — targeted snapshot (18 destinations + `r6/cache/modded/final.redscripts`), 18 files staged atomically (`HUDPainter.archive` + `.xl` to `archive/Mac/mod/`, 14 `.reds` under `r6/scripts/HUDPainter/`, `r6/config/redsUserHints/HUDPainter.toml`, `r6/storages/HUDPainter/DEFAULT.json`), `scc` compiled the 14 reds ("Output successfully saved"), preflight PASS; the tool flipped the status `deferred → staged` (later `staged → installed` once the in-game gate was confirmed).
- **The zip's own hints were the dependency list:** its `redsUserHints` toml declared `MISSING_REDFILESYSTEM` (`DeleteFile`), `MISSING_REDDATA` (`import RedData`) and `OUTDATED_CODEWARE` (`resource.parameters`, Codeware 1.11.0+); with RedData 0.11.1, RedFileSystem 0.16.1 and Codeware 1.21.2 installed, those hints no longer fail `scc`.
- **Storage/JSON proof without a second `GetStorage`:** RedFileSystem grants a storage name once per session (a second `FileSystem.GetStorage("HUDPainter")` call revokes it permanently), so the throwaway probe used the mod's public `HudPainterStorage.Get()` accessor, wrapped `SingleplayerMenuGameController.OnInitialize`, and printed via `ModSettings.MacLog`: `[ms] script: [HudPainterProbe] missingDefault=false active=DEFAULT presets=1 items=102 first=MainColors.Red afterSave=DEFAULT,probe_tmp, afterDelete=DEFAULT,`. That proves storage granted, `DEFAULT.json` parsed through RedData `FromJson` into `HudPainterStyleDTO` (92 default + 10 johnny = 102 colour items), `SaveNewPresetData` (RedData `ToJson` + RedFS `WriteJson`) created and listed `probe_tmp.json`, and `DeletePreset` removed it. The probe was then deleted and `scc` recompiled (probe symbol count 0); `r6/storages/HUDPainter` holds only `DEFAULT.json` again.
- **Logging channel:** HUD Painter's own `ModLog` is gated off by default (`EnableHudPainterLogs() = false` in `Utils.reds`) and `FTLog` is not captured on this setup — probes use `ModSettings.MacLog`. Mod Settings does see the mod's config vars: stdout carries `[ms] loaded HudPainter.HudPainterWorldMapSettings.*` (8 rows, `enableCustomWorldmap` default false) plus `HudPainterModSettings.hideMenuIntegration`.
- **Boot:** `out/launch-hud_painter-verdict.json` and `out/launch-hud_painter_probe-verdict.json` both PASS — 8 frameworks, 0 attach failures, 38 services `OnLoad` (incl. `HudPainter.HudPainterWorldMapPatch`, `HudPainter.PatchMinimapStyle`, `InsertHudPainterMenuItem`, `HudPainter.HudPainterStorage`), no crash markers, menu reached. The 29.6 s first tick on the first boot was the Epic login stall; baseline 3.2 s, menu 8.1 s. red4ext log: `Access to storage "HUDPainter" has been granted.` + `Storage path: .../r6/storages/HUDPainter`.
- **Resolved risk — resource-baked controller names:** the archive's packed `inkWidgetLibraryResource` binds its gameController names (`HudPainter.HudPainterController`, `HudPainter.CustomColorPickerController`, `HudPainter.HudPainterPreviewController`) as resource-baked CNames, which the engine resolves by CName hash. `tools/gen_mac_names.py` scans for `Item:Qualified.Class` strings and so adds nothing for these bare class names — no `gen_mac_names` run was needed. The ColorPicker's 3 injected sliders use `settingsSelectorInt:HudPainter.CustomColorPickerSliderController` via Codeware injection. The main-menu menu opening in game (2026-12-19) confirms the packed widgets bind; the `WidgetsPreview` preview showing real HUD widgets was confirmed working the same day.
- **Uneven preset application (root-caused 2026-12-19):** two Mac-port gaps: `HudPainterStorage.activePreset` was lost every launch (Codeware `LoadState` before script classes existed; §3.4), and at boot `PatchTheme` could not `NameToString` resource-only `MainColors.*` keys (only 32/92 were script-pooled). Codeware fix: state load at `OnInitializeScripts`, plus `MacExtraNames.txt`'s 94 `MainColors.*` keys in `MacNames.txt`, pooled by `EnsureMacNames()` before resources load. Remaining unevenness is mod/game design: HUD Painter patches only `styles[0]` of `main_colors`/`main_colors_johnny`; importing styles copy resolved `MainColors.*` values at compile and never refresh them (so a preset change through Apply needs a restart), literal-color menu styles (`common_button.inkstyle`, `buttons_pause_menu.inkstyle`), already-spawned widgets and device-specific hints (`base_buttons.inkwidget`: keyboard indicator binds nonexistent `MainColors.MindBlue`, gamepad uses `ActiveBlue`) do not all follow.
- **HUD Painter importer fix (retired 2026-12-20):** ~97 inkstyles import `main_colors.inkstyle` and reference `MainColors.*` (`importers.json` = 97 styles); the engine copies the resolved values into each importer at compile (`0x104cf9084`) and never refreshes them. That copy-at-compile mechanism is real, but an A/B test on 2026-12-20 with the `FROST WHITE PURPLE` preset active measured 31 points and showed no visible difference at boot — importers already copy the patched colours, most likely because an importing style compiles only after `main_colors.inkstyle` has loaded and HUD Painter has patched it. The fix was retired to `porting/hudpainter/archive/` and removed from the game. Lesson: measure before keeping a fix built on a proven mechanism; the mechanism still means a preset change through Apply reaches importing styles only after a restart.
- **Preset `FROST WHITE PURPLE.json`** (in `porting/hudpainter/` and `r6/storages/HUDPainter/`): Icy Frost with blue/cyan → soft lavender-white, Active*/accent keys → purple. User-confirmed.
- **Measure screenshots before believing a colour complaint or a probe count:** the reported sky blues were Icy Frost's own red-family values.
- **A widget-tint probe undercounts:** async-spawned children are missed and only some keys are seen.
- **Overlap risk:** 9 `@wrapMethod`-on-`@wrapMethod` collisions with installed UI mods (healthbarWidgetGameController.OnInitialize/OnUninitialize; QuestTrackerGameController.OnInitialize; WeaponRosterGameController.OnInitialize/OnUninitialize/Fold; MenuHubGameController.OnInitialize; PauseMenuGameController.PopulateMenuItemList; SingleplayerMenuGameController.PopulateMenuItemList) — compiles, but behaviourally fragile. No `@replaceMethod`, no addMethod/addField/class/module/path collisions.
- **In-game gate found a dormant Codeware allocation path (fixed at layer 1):** activating the
  saved preset `JOK` crashed (`[crash] signal=11 code=2 addr=0x10`, `Allocator<PoolDefault>::Alloc`
  ← `ResourceTokenWrapper::RegisterCallback`) because Codeware's vault lacked `PoolEngine` /
  `PoolRefCount` / `PoolDefault` (§ 3.4) — a redscript mod can exercise a dormant framework C++
  allocation path, so the fix is the three vault pool rows in the Codeware port, not a
  guard/rule/mod patch; a throwaway probe driving `HudPainterStorage.Get()` →
  `SaveActivePresetName("JOK")` → `PatchCurrentInkStyleResource()` logged
  `[HPActivateProbe] PatchCurrentInkStyleResource returned; active=JOK` in boot `hp_activate`
  (PASS, 8 frameworks, no crash), probe removed and cache recompiled; the current release bundle
  `out/macwall-frameworks-epic25-v0.2.1.zip` (built 2026-12-23) carries the Codeware R23 build,
  the ArchiveXL port and RedData/RedFileSystem, superseding v0.2.0. The user retried the preset activation
  afterwards and it worked — the saved `JOK` preset applied custom HUD colours in game — confirming
  the fix; the status flipped `staged → installed`.
- **In-game gate confirmed 2026-12-19 (user):** the HUD Painter entry on the main menu opens; the
  saved preset `JOK` activates and custom HUD colours apply after the Codeware vault fix (R23,
  § 3.4); map colours are editable from Mod Settings and HUD Painter; `JOK.json` survived a full
  game restart (saved 10:29, game relaunched, JOK activated successfully afterwards). The earlier
  probe results stay true (storage grant, 102-item `DEFAULT.json` parse, save/list/delete
  round-trip, Mod Settings vars).
- **Fully functional — confirmed in game 2026-12-19 (user):** the pause-menu entry, the
  `WidgetsPreview` preview showing real HUD widgets, preset delete via the UI, the gameplay
  cross-check of the colliding HUD mods (Dark Future needs bars + radial, Cyberware-EX health bar,
  Trigger Mode Control roster indicator; 9 wrap collisions) and the world-map theme-follow
  (`enableCustomWorldmap`) all work. The user's test preset `r6/storages/HUDPainter/JOK.json` was
  deleted afterwards at their request (HUD Painter restores `DEFAULT` if the persisted active preset
  file is missing); the storage holds `DEFAULT.json` and the Icy Frost preset
  `CHRISTMASPUNK ICY FROST.json` and `FROST WHITE PURPLE.json`. Also note the archive's 2 CMesh are world-map road meshes tied to
  the 2 CMaterialTemplates (Wave-1 recon; no 3D preview).

### 3.11 Native Settings UI, Deceptious Quest Core and DQC Utilities (the 2026-12-19 batch)

Three mods admitted 2026-12-19 and boot-verified together; all three are now `installed`.
The shared boot
(`launch_check --tag nsu_dqc_batch --expected-plugins 8 --require-plugin TweakXL`,
`out/launch-nsu_dqc_batch-verdict.json`, log `out/launch-nsu_dqc_batch.log`) passed: 8 plugins
(TweakXL, Cyber Engine Tweaks, RedData, Mod Settings, ArchiveXL, MacWall Gateway, Codeware,
RedFileSystem), 0 attach failures, no crash markers, no fatal marker, 38 services `OnLoad`,
stages loader 1.0 s / plugins 1.0 s / scripts 3.0 s / window 4.0 s / menu 9.0 s, `first_tick_s`
3.3512. The CET log (`red4ext/plugins/cyber_engine_tweaks/scripting.log`) shows at 12:39:15
`Mod DeceptiousQuestCore loaded!` and `Mod nativeSettings loaded!`, at 12:39:21
`[NativeSettings] NativeSettings lib v.1.97 initialized!` followed by
`LuaVM: initialization finished!`, and no Lua errors, tracebacks or failed lines after 12:39. The
game was launched once and stopped by the check.

- **Native Settings UI 1.97** (`native_settings_ui`, Nexus 3518) — a pure CET Lua settings library:
  5 files under `red4ext/plugins/cyber_engine_tweaks/mods/nativeSettings/`, declaring CET 1.25 in
  `init.lua:5`; consumers reach it via `GetMod("nativeSettings")`, and it `Override`s
  `SettingsMainGameController`, `gameuiMenuItemListGameController` and the selector controllers
  (its Lua calls `wrapped()`, so Mod Settings' redscript wraps still run). Behavioural overlap, not
  a file conflict. It is a mod entry, not a RED4ext plugin — the eight plugin frameworks in
  `data/frameworks.json` are unchanged.
- **Deceptious Quest Core 3.3.3** (`deceptious_quest_core`, Nexus 7831) — archive + ArchiveXL `.xl`
  only (`zDeceptiousQuestCore.archive` + `.xl` in `archive/Mac/mod/`): streaming block, journal and
  onscreens for all 19 locale keys mapped to the en-us file, so no locale goes blank. No scripts,
  tweaks or input. Overlap scan cleared: only Dark Future reads the `deceptious_idle` quest fact.
  `gen_mac_names.py` re-run: 26 archives, 2 with names, 13 names, `MacNames.txt` unchanged.
- **Deceptious Quest Core Utilities and Settings 1.3.2** (`deceptious_quest_core_utilities`,
  Nexus 24404) — 3 CET Lua files under `DeceptiousQuestCore/` (bundled GameUI v1.2.3); needs Native
  Settings UI 1.97 and Deceptious Quest Core 3.3.3 at runtime (no metadata in the zip, so `requires`
  stays null per field). It registers a Native Settings tab and flips the DQC quest facts
  `deceptious_quest_01..30`.
- **Status:** all three are `installed` in `mods.yaml`; no entries are `staged`.

### 3.12 The 16 Deceptious addon mods (the second 2026-12-19 batch)

Sixteen Deceptious addons admitted 2026-12-19 and boot-verified together in one shared boot: the
15 Deceptious-family mods plus `deceptious_family_09`. All sixteen were confirmed working
in game 2026-12-19 and are `installed`.
The batch rides the three mods of §3.11 (Deceptious Quest Core 3.3.3, DQC Utilities 1.3.2, Native
Settings UI 1.97) and the installed ArchiveXL 1.27.4 / TweakXL 1.11.4 / Codeware 1.21.2 / CET
1.38.1 stack. No mod zip carries requirement metadata, so `requires` stays null per field.

- **Admission:** `macwall_admit --apply <id>` **PASS** for all sixteen — reports
  `out/macwall/admit-<id>.report.md`. Payload classes: archive-only (`deceptious_family_01`,
  `deceptious_family_02`); archive + ArchiveXL `.xl` (`faster_checkpoints`, `californication`,
  `deceptious_family_03`, `deceptious_family_04`, `deceptious_family_05`,
  `deceptious_family_06`, `deceptious_family_07` 2 `.xl`); archive + `.xl` + TweakXL YAML
  (`hot_fuzz` -> `r6/tweaks/HotFuzz.yaml`, `deceptious_family_08` -> `r6/tweaks/DeceptiousFamilyMod08/*.yaml`);
  archive + `.xl` + CET Lua (`deceptious_family_09` -> 3 files under
  `cyber_engine_tweaks/mods/DeceptiousFamilyMod09/`); archive + `.xl` + redscript compiled by
  `scc: true` (`weeee_new_h10_exit`, `deceptious_family_10`, `encore`, `deceptious_family_11` 2
  `.reds`). None uses `inputs`.
- **Sharing the boot:** the shared launch
  (`launch_check --tag deceptious_batch --expected-plugins 8 --require-plugin TweakXL`,
  `out/launch-deceptious_batch-verdict.json`, log `out/launch-deceptious_batch.log`) passed: 8
  plugins, 0 attach failures, no crash markers, no fatal marker, 42 services `OnLoad`, stages
  loader 1.0 s / plugins 1.0 s / scripts 3.0 s / window 4.0 s / menu 9.0 s, `first_tick_s` 3.8.
  CET log (`red4ext/plugins/cyber_engine_tweaks/scripting.log`): 12:53:35 `Mod DeceptiousQuestCore
  loaded!`, `Mod nativeSettings loaded!`, `Mod DeceptiousFamilyMod09 loaded!`; 12:53:41
  `[NativeSettings] NativeSettings lib v.1.97 initialized!` and `LuaVM: initialization finished!`;
  no Lua errors or tracebacks after. TweakXL 12:53:33 reads `HotFuzz.yaml` and
  `DeceptiousFamilyMod08/DeceptiousFamilyMod08*.yaml` with only the pre-existing
  `Items.Preset_Defender_Pimp.gravitySimulation` WARN. `gen_mac_names.py` re-run after the batch:
  43 archives, 2 with names, 13 names, `porting/codeware/MacNames.txt` unchanged.
- **Status:** all sixteen are `installed` (the 15 Deceptious-family mods plus `deceptious_family_09`), confirmed working in game 2026-12-19.

---

## 4. Mod-by-mod lessons, by failure class

| class | mods (manifest id) | what it taught |
|---|---|---|
| **Archive-only** | `preem_scopes`, `skip_intro_logos`, `level_80_cap` (YAML-only) | Zero cost: the mod is an archive (no `.xl` needed) or YAML only. `level_80_cap` was the Batch-1 smoke test; TweakXL's own log was empty on that run, the next run listed the file — absence of a log line is not absence of effect. |
| **Redscript-only / mixed** | `reset_attributes_always_available`, `all_vanilla_clothes_atelier`, `virtual_atelier`, `immersive_timeskip`, `nca_lite`, `trigger_mode_control`, `dark_future`, `they_will_remember`, `inventory_adjustments_hub`, `always_first_equip`, `extra_iconics`, `limited_hud` | Single scripts cost nothing. Ordering matters: `virtual_atelier` before its store mods; `trigger_mode_control` before `extra_iconics` (it supplies 7 refs). `immersive_timeskip` uses its author's `ReplaceIngameTimeskip` switch so the hub's Skip Time button opens ITS (Mod Settings could not capture a pad key at the time). `dark_future` needed **no Mac start patch** — it starts from `@wrapMethod(RadialWheelController) OnLateInit`; the earlier `DFMacStartService` / `DFMainSystem` workarounds were removed once the `FromString` ABI bug was fixed. |
| **TweakXL tweaks** | `level_80_cap`, `extra_iconics`, `combined_cyberware_tweaks`, `unlocked_attachments` | `extra_iconics`: the `attachmentSlot` fix needs `$props: AutoFlats`; a TweakXL error can be **cross-mod**, not 2.5 drift (missing provider = TMC). June-2026 tweaks predating the toolkit are kept and hashed into the manifest. `unlocked_attachments` slots appear on iconics; the physical attach step is an open cosmetic eyeball. |
| **Archive + TweakXL** | `auto_drive_unleashed` | Admitted, boot-verified and confirmed in game 2026-12-19 (AutoDrive drives above vanilla's 90 km/h cap, up to 250 km/h): one archive override (`default_vehicle.behavior`, AutoDrive limit 90 -> 250 km/h) plus 3 Driving inline records cloned in a TweakXL YAML and `Driving.Autodrive_Driving` re-pointed at them. `tweak_lint` 0 FAIL; boot TweakXL reads the YAML with no mod-related WARN/ERROR (the lone WARN is the pre-existing `Items.Preset_Defender_Pimp.gravitySimulation` hash collision). The 92-file lint's 4 UNKNOWN (Extra Iconics `SeijaxIconics/ScyllaAndCharybdis.yaml` `attachmentSlot`) and 1 unresolved (`immersive_third_person/api_level.yaml` `Int32`) are all pre-existing and none from AutoDrive. |
| **FOMOD option zip** | `icy_frost` | Admitted, boot-verified and confirmed in game 2026-12-19 (theme, menu background and the HUD Painter preset all work): a FOMOD is admitted by choosing its top-level option folders in the manifest (`pick:`): prefix stripped before the mapping contract, everything else skipped — no repack (author forbids modification). 00 Theme (5 archives + HUD Painter preset) + 01 Dark Background (archive + menu-background reds); 02 Photo differs only by `PhotoOnInventory() = true`; switching options needs remove-then-re-admit. reds wrap 13 menu controllers (5 wrap-on-wrap overlaps). |
| **CET Lua** | `immersive_first_person`, `immersive_third_person`, `native_settings_ui`, `deceptious_quest_core_utilities`, `deceptious_family_09`, `native_interactions` (deferred) | IFP was the **first CET Lua mod on this setup** — its overlay window appeared (confirmed in game). Both IFP and ITP ship Windows `.dll`s: listed in `exclude:`; the Lua `pcall`s every native call and degrades to "RED4ext native plugin unavailable". ITP's own `pluginMissingNotice` names the losses (near-camera head fade stays, sprint only toward the camera, Pickup range inert). |
| **Archive + ArchiveXL (journal)** | `deceptious_quest_core` | Installed 2026-12-19 (shared boot `nsu_dqc_batch`): 2 files (`zDeceptiousQuestCore.archive` + `.xl`), no scripts. The `.xl` declares a streaming block, a journal and onscreens for 19 locale keys all mapped to the en-us file, so every locale resolves rather than blanking. |
| **CET settings library** | `native_settings_ui` | Installed 2026-12-19 (shared boot `nsu_dqc_batch`): a CET Lua library with no plugin of its own, reached by other mods through `GetMod("nativeSettings")`. Its CET `Override`s on the Settings controllers sit on top of Mod Settings' redscript wraps and call `wrapped()`, so both stay live. DQC Utilities 1.3.2 depends on it and on DQC 3.3.3 at runtime with no metadata in its zip (`requires` null). |
| **Native DLL = the mod** | `in_world_navigation` | Deferred as a separate port (MIT source, same stack as Mod Settings; MEDIUM ≈ 0.5–1 day static/build + 1–2 boots and in-game gates). Its only live hook hash (`3770693656`, `MinimapContainerController.UpdateGPSPath`) is absent from the DB — must be derived first. |
| **Compile shims** | `always_first_equip` | Line 1023 calls `TryConsumeNeedFirstEquipDualWield`, defined nowhere and not on `EquipmentBaseTransition` in 2.5.0. `porting/alwaysfirstequip/AlwaysFirstEquipShim.reds` adds it returning `false`, declared as `stage_files` on the manifest entry and staged by `macwall_admit` at `r6/scripts/zz_modkit_compat/` (see `porting/alwaysfirstequip/README.md`). Cost: no forced first-equip when a dual-wield pair forms. |
| **Root-caused exclusion** | `inventory_adjustments_hub` → `exclude: [r6/scripts/InventoryAdjustmentsHub/modules/darkFutureSupport.reds]` | It wraps `UpdateAllBarsAppearance`, which Dark Future only `@addMethod`s to `BackpackMainGameController` in **another file**. The game-bundled `scc` cannot resolve a `@wrapMethod` of a mod-added method (control probe: wrapping a game-native method on the same class resolves; wrapping any DF-added method fails; declaring the wrapper in DF's module does not help; the `@if(ModuleExists)` guard is not the cause). Cost: backpack needs-bar colour tinting only — DF's own bars still update. |
| **Deferred (map flicker)** | `realistic_map_4k` | Map flicker/stutter on this build; vanilla is smooth. A 16K replacement is **not** a fix — it increases streaming pressure. Archive kept aside, out of `archive/Mac/mod`, guarded by a `compat_rules.json` invariant. |
| **Overlaps, not conflicts** | `nca_lite`, `dark_future`, `they_will_remember`, `immersive_timeskip`, `cyberware_ex`, `equipment_ex` | Static collision scan distinguishes `@replaceMethod` (a real clash) from `@wrapMethod` (compiles; the wrap runs around the replacement — e.g. Always First Equip replaces `HandleWeaponEquip` which TMC only wraps). **Behavioural** overlap is not a file conflict (NCA Lite / DF / TWR all touch ambient AI; TWR tuning overlaps DF and NCA). |
| **Requirement parsing** | all | Minimum framework versions come from a mod zip's own `r6/config/redsUserHints/*.toml` (`TWEAKXL_12101` = 1.12.1, `CODEWARE_12103` = 1.21.3, `ARCHIVEXL_12808` = 1.28.8) and from CET Lua's `requireCET(...)`. Note EquipmentEx's toml names 1.28.7 for a ref and 1.28.8 for a method → effective min 1.28.8. `requires: null` means **no metadata**, not "no dependency". |
| **Held framework bump** | `cyberware_ex` 1.7.0 (installed 1.5.6), `equipment_ex` 1.3.1 (installed 1.2.9), `native_interactions` 1.1.5 (deferred) | All-or-nothing campaign: Cyberware-EX needs TweakXL 1.12.1 + Codeware 1.21.3; Equipment-EX needs ArchiveXL 1.28.8 + TweakXL 1.12.2 + Codeware 1.21.4; Native Interactions needs Codeware 1.21.0 + ArchiveXL 1.28.0 + CET 1.38.1 (CET is already there). Cyberware-EX and Equipment-EX count as `installed` and the console proposes their upgrades (not a blocker); they overwrite the same script trees as the installed versions — stage nothing alone. **Never bump a framework mid-batch.** |

---

## 5. Recurring bug classes (the pattern catalog)

### 5.1 ABI shape mismatches on Windows-declared signatures
Windows SDK headers declare types that do not exist on arm64 macOS. `IType::FromString`: SDK `(void*, const CString&)` vs game `(void*, const char*, uint32_t len)` — a garbage length argument. `EInputKey::FromString` and every mod-added enum `FromString` SIGBUS. Entry-point APIs use `RED4EXT_C_EXPORT`/`RED4EXT_CALL`, not `__declspec`/`WINAPI`. **Detect:** sample the stall or symbolize the fault frame; read the game's *own* call sites (disassembly) for the real shape. **Fix:** a boundary shim (`MacTypeFromString.hpp`) used by every call site — never patch each caller ad hoc. **Never trust a signature without a boot proof.**

### 5.2 Vtable / hard-coded offset errors, and virtual-call fixes
The raw-input hook read `buffer+8` while the game reads the buffer through virtual `GetInputs()` (`vt+0x10`). `inkWorldLayer` is `0x1B0` on macOS vs SDK `0x1B8`. `GetInputs()` was the single-line fix that made Codeware `Input/Key` fire after the hook had been installed and firing for 8860 calls. **Detect:** compare against the game's own neighbouring code; the hook's hits say whether the entry point is right, not whether the field offsets are. **Fix:** call the accessor the game calls.

### 5.3 Wrong twin / clone functions
Two byte-identical functions; one has no callers. `AsyncSpawnFromLocal`: rows pointed at `0x4cfbd84` (dead) instead of `0x4cfbc58` (live, called by the ink-layer spawning twins). `AttachWidgetTree`: `0x4c69904` gave every controller the layer's animation processor as owner (`+0x70`) instead of the proxy (`+0x90`). Both were valid `LC_FUNCTION_STARTS` starts and passed `table_lint`. **Detect:** enumerate all callers of the address; a hook with 0 hits despite a live feature path is a twin. **Fix:** `db_fix.py` from `data/db_corrections.json`, then rebuild and resync the installed DB.

### 5.4 RTTI vs ExtraFlats vs runtime schema mismatches
Three "truths" exist for a TweakDB property: the game's RTTI, TweakXL's `ExtraFlats`/`InheritanceMap`, and the runtime record. `weaponAttachmentSlotID` exists in RTTI only. **Detect:** `tweak_lint.py` (reads all three, reports `UNKNOWN` with a reason, never PASS). **Fix:** `$props: AutoFlats` + explicit `TweakDBID(...)` on the real flat. **Keep a decline log** (`data/compat_rules.json`) with the boot evidence in the reason.

### 5.5 Async and queued delivery assumptions
"Call returns → handler ran" is false twice: (a) `InkLayer_RegisterListener`/`QueueEvent` dispatch goes through a listener list and events can be dropped by an owner mismatch; (b) the key-binding closure's delivery at `1:0x104b59a58` is a mutex-guarded `DynArray::push_back` — queued. Clearing the hand-off slot in the detour lost the key; the pending value must survive until the consumer takes it. **Rule:** never zero handed-off state at the producer; add an explicit take/clear step at the consumer and disarm there.

### 5.6 Multi-fire input on macOS
One physical mouse release reaches `OnRelease` once per input action bound to the button (~20 actions). Toggles flipped 10–20 times per click; the last write won at random and persisted `false`. **Fix:** `if !e.IsAction(n"click") { return false; }` plus unregister-before-register. Also relevant to reruns: ITP and Mod Settings both wrap `SettingsSelectorControllerKeyBinding.OnRelease`. **Detect:** trace the handler's action name.

### 5.7 Deadlock classes
- **Cross-thread:** main thread in `JobHandle::Wait` on a job worker spinning on a byte lock (the TWR tab freeze). **Design of a lock guard:** bounded acquire in ms-napped bursts; on timeout **skip** the operation and let the job finish; make a fresh dead-lock check (byte ∉ {0, 0x80}) skip instantly instead of waiting; log rate-limited; give it an `ini` off-switch.
- **Same-thread self-deadlock:** a write-locked byte lock followed by a getter waiting on the same lock (Equipment-EX wardrobe: the game holds the owner's `gameAttachmentSlots` byte lock and calls `GetSuffixes`; ArchiveXL's inner-sleeves check waited forever). **Fix:** a non-blocking try-acquire (`SlotsReadGuard`) — if write-locked, skip the check and keep the game's suffix (§ 3.3).
- **The lock byte is not a mutex:** the game's release only clears when the byte is exactly `0x80`; anything else is stale/dead forever.
- **Never conclude a deadlock from a sample alone** — an unfocused game sleeps in `usleep`. Check the watchdog `frontmost=` and the WindowServer log first.
- **Skip = leak, not lock:** a static full disassembly proved the LayerProxy helper leaves no lock held and no refcount unbalanced when skipped.
- Upstream precedent worth reading: ArchiveXL's `ExtensionGuard` documents five deadlock-free rules; Codeware's `WidgetBuildingService` ABI hunks (return-vs-outparam `GetLayer`, `SyncComponentHandle`) are an optional deeper fix for the stale-object family.

### 5.8 Engine-only code paths and unsupported gaps
The game's `Item:Controller` splitting exists behind flag `0x9af3888`, always 0 in 2.5.0 (sync `0x4b06630`, async `0x4b06e7c`, finish `0x4b06a70`). `scripts->Add` is not run by RED4ext 1.29.1. Direct `ArchiveXL::RegisterArchive` traps. CET `AddToInventory`/`GetSingleton`/`GameOptions`/Oodle names are documented gaps, not bugs to hack around. **Rule:** state the gap, use the working path, leave a note.

### 5.9 "Deliberate design of the mod" vs bug
TMC's swap key appeared inert. Cause: test procedure + config — BurstFix weapons are single-mode **by design**; `overrideTech`/`overrideOthers` had been toggled off; the key shown in Mod Settings is the live `user.ini` value. Confirmed with a `ManualTriggerSwap`-tagged weapon (`Items.SJ_Desert_Snake`). **Rule:** test with the right weapon; check the mod's own design notes before filing a bug; read the live config, not the displayed default.

### 5.10 Cross-file script-compiler limits
The game-bundled `scc` cannot resolve a `@wrapMethod` of a method that another file `@addMethod`s. It cannot be worked around from redscript without touching the provider mod. **Fix:** declare an `exclude:` in the manifest (the pipeline honours it in `--plan` and deletes a previously staged copy on re-apply) and record the cost. Detect early with a 10-line throwaway wrap probe before a full admission.

### 5.11 OS-level interference
- **App Nap** after focus loss stopped game logs and looked like a hang → `NSProcessInfo` activity assertion + `frontmost=` in the watchdog.
- **Game Mode / CGEventTap:** a synchronous KeyDown tap at ~45 ms delays or drops keyboard input. Quit such apps before an input test.
- **Keyboard remappers** mapping the overlay key (backtick) to a chord; F11 hijacked by macOS.
- **A boot with the window opening unfocused** (`frontmost=0`) never draws → a test fails for OS reasons, not code; relaunch focused.
- **Write scripts defensively:** a killed checker can leave the game running; never wrap launch checks in an external `timeout`.

---

## 6. Verification and evidence methodology

### 6.1 Positive evidence rules
- **A hook installed is not a hook fired.** Count both: `red4ext/logs/hookstats.json` records `installed`, `image_offset`, `hits`; diagnostics print first-hit lines (`[cw] input first non-empty`, `[cw] dispatch …`, `[ms] capture pad key=… generic`). Upstream's `archive-loader` treats "installed but no callbacks" as a distinct outcome — copy that.
- **A plugin loading is not a feature working.** Require the plugin's own work to appear in its log (hooks attached, natives registered, macros, archive registered, factory loaded, `ProcessScriptData` classes count).
- **`red4ext_plugin_check` OK only means flags are set**, not that offsets are right. **`HookAttach` is logged before the call.**
- **A boot is verification, never discovery.** Static gates first; one boot per milestone; an explicit written expectation before each boot.
- **A tool that says `UNKNOWN`/`SKIP` is worth more than one that guesses.** Never weaken a check to make it pass; a failed acceptance check reported honestly is a valid result.

### 6.2 Tools and what they can and cannot prove

The static gates (`table_lint`, `hook_preflight`, `plugin_loadcheck`, `plugin_triage`, `golden_oracle`,
`preflight`, `score_candidates`/`sig_scan`) and their exact proof limits are tabulated in
`docs/WINDOWS_TO_MACOS_PORTING.md` ("Static tooling: what it proves and what it cannot"). The ones
that concern the mod/admission layer:

| tool | proves | cannot prove |
|---|---|---|
| `tools/tweak_lint.py` | YAML refs/properties against game + `ExtraFlats` + zips; `UNKNOWN` with reason | runtime acceptance |
| `tools/db_fix.py` | correction is evidence-checked, reversible, `expect`-guarded | whether the new address is right (that is the boot's job) |
| `tools/macwall_admit.py`, `macwall_remove.py` | the whole admission/removal pipeline, verbatim report, status rewrite only on PASS | in-game behaviour |
| `tools/launch_check.py` | stage reached (`loader → plugins → scripts → window → menu`), timings, sample on a silent load | gameplay |
| `tools/classify_boot.py` | boot verdict from logs + `.ips` | gameplay |

**Scorer policy:** `score_candidates.py` / `sig_scan.py` are a candidate ranker with tiers for
review, never an auto-accept path. The 60.8 % leave-one-out is inflated by circularity; a biased
holdout recovered 4/24; a blind 15-anchor re-derivation got 4 derived, 11 failed and 2
disagreements (both resolved in the DB's favour).

### 6.3 Sampling, logs, and reading crashes
- **`/usr/bin/sample <pid> <secs> -file …`**, never bare `sample` — a shadowing Python script on PATH can masquerade as `sample`.
- `launch_check.py --sample-after N` samples the main thread while the load is silent — that is how `IType::FromString` was found.
- `tools/freeze_sampler.sh <launch-log-file>` watches the MacWall watchdog line and samples when `last_hit_ago_ms > 45000`. **It needs the game frontmost to be meaningful** (the whole point of the `frontmost=` field).
- Read the newest `red4ext/logs/red4ext-*.log`, the plugin logs, and the two-line `.ips` crash report macOS writes — symbolize every frame before theorising.
- `r6/cache/last_compile.log` can be a stale failed compile; the current log is `r6/logs/redscript_rCURRENT.log`.
- **Timestamped sessions beat a single log.** A single shared launch log used to be truncated on every launch and lost the lag evidence; now each launch writes its own `macwall-launch-YYYYMMDD-HHMMSS.log` (newest 20 kept). Until a tool is fixed, `| tee <unique-file>` when evidence matters.
- **A stage-time log is a diagnosis tool:** loader → plugins → scripts → window → menu with seconds since launch tells a slow load from a hang.

### 6.4 Snapshots, rollback, and tool honesty
- Snapshot before every write; **targeted** by default (`scripts/snapshot.sh --path P …` / `--paths-file`, ~7.5 MB vs ~1.4 GB).
- **`scripts/restore.sh --snapshot FILE` merges** — delete newly staged files before restoring, or they survive.
- **Removal must recompile.** The first real `macwall_remove` deleted a `.reds` and flipped the status but never recompiled the blob, so the mod stayed live in game. Now any removal touching `r6/scripts/` recompiles with `scc`; status flips **only after** a successful compile; compile failure = exit 4 + "Inconsistent state" report and a manual recovery recipe.
- **Admit must write the status it claims.** `macwall_admit` now rewrites `deferred → staged` on PASS only (installed and staged kept; unknown/legacy statuses read as deferred), via the same atomic rewrite module as remove.
- **Tests must not pin volatile fixtures.** TUI tests derive counts/ratios from rendered rows instead of hard-coding values that change with every run. Offline `--self-test` for every tool that edits the tree.
- **TUI launch state revalidates against the live process** (`try_wait` + `pgrep` fallback) so quitting the game frees the controls without a restart.
- **Every report is a claim.** Real misses caught by re-checking: a preflight run claimed 0 FAIL while its own output listed 26; a linter's "40 problems" was one hash in 40 copies of the table; a holdout derivation's premise was false.

---

## 7. Symptom -> first check

| symptom | likely class | first check | fix pattern |
|---|---|---|---|
| `SIGKILL (Code Signature Invalid)`, fault in `MacRows`/`memcpy` | patched signed `__TEXT` page | `codesign --verify --strict <dylib>` | `codesign --force --sign - <dylib>` |
| Startup SIGBUS right after adding a hook/guard | ABI shape (wrong arg count / clobbered register) | disassemble the target's full ABI, count args | match the exact signature (`void(x0,x1)` etc.) |
| SIGBUS in RTTI/type init, `ldr x9,[x8+0x88]` | wrong DB row / Steam residual | `table_lint` + `hook_preflight`; `image_index.py funcstart` | `db_fix.py` from `data/db_corrections.json` |
| `SIGSEGV` with `vtable+0xC8 = 0` after a rebuild | old script cache under new plugin / trap stub | check plugin version inside `r6/cache/modded/final.redscripts` | map the real anchor; recompile with `scc` |
| Plugin won't load: `dlerror` / `Attach failed error=-2` | unresolved symbols, or SDK overlay regenerated with Steam rows | `plugin_loadcheck.py` layer 1; for CET re-check `Relocation-inl.hpp` | compile stand-ins in (`MacVault.cpp`); rewrite the SDK overlay with the Epic rows before the build (`porting/cet/README.md`) |
| Feature silently absent, no crash | hook on dead twin/wrong clone; wrong virtual offset; event dropped by guard | `hookstats.json` hits, caller census, `[cw]`/`[mw]` lines | point the row at the live function; use the virtual accessor |
| Empty UI list/grid, page loads but no rows | resource-baked `Item:Controller` names have no text; owner mismatch | grep `mac names` line; check `Data/MacNames.txt`; dispatch census | `gen_mac_names.py`; `AttachWidgetTree` row fix |
| First tick ~95 s, then menu | `IType::FromString` ABI | `launch_check --sample-after`, sample main thread | `MacTypeFromString.hpp` at every call site |
| Game hangs, process alive, watchdog kills at ~120 s | deadlock vs App Nap | watchdog `frontmost=` + WindowServer log; `freeze_sampler.sh` | if frontmost=0 → App Nap assertion; if frontmost=1 → inspect threads/job wait |
| Toggle flips many times per click | multi-fire input | trace handler's action name | `IsAction(n"click")` guard + unregister-before-register |
| Input/Key callbacks never fire though hook fires | buffer read through hardcoded offset | `hookstats` + first non-empty buffer line | virtual `GetInputs()` |
| Pad keybinding reverts / not captured | vanilla capture closure rewrites/drops pad keys | `[ms] capture pad key=` trace | gated detour + pending key survives until consumed |
| `[ERROR] Unknown property X` from TweakXL | RTTI vs ExtraFlats schema | `tweak_lint.py`; `compat_rules.json` | `$props: AutoFlats` + `TweakDBID(...)`, not a rename |
| `scc` `UNRESOLVED_METHOD` on a `@wrapMethod` | cross-file wrap of a mod-added method | grep which file `@addMethod`s it | manifest `exclude:` (or a shim for a missing callee) |
| `UNRESOLVED_METHOD` for a helper no mod defines | broken compile (mod port bug) | grep the mod + 2.5.0 scripts | `r6/scripts/zz_modkit_compat/` shim; record the cost |
| Mod still active after removal | script cache not recompiled | grep blob for the mod's symbols | `scc` recompile; status only after success |
| Every check FAILs only when the window was unfocused | OS: `frontmost=0` | launch log | relaunch focused; no code change |
| Crash inside a diagnostic probe | buffer/size bug in the probe | read the probe's `ProbeReadable` call vs scratch size | enlarge scratch, cap `aSize` |
| Game starts, then "attach failures" appear | DB UUID/version mismatch or DB-present unverified rows | `verify.sh`; `red4ext_plugin_check` | match UUID `C2BDBD51…` / 2.5.0; resolve or remove unverified rows; never fake `verified` |
| One anchor verified-but-wrong crashes a boot | wrong twin / containing function | callers, prologue, vtable slot, RTTI name | revert to honest count; `db_fix.py` with evidence |

---

## 8. Process maxims for the next port

1. **Read the record first; verify the premise before optimising it.** The "111 anchors" plan targeted a gate that did not matter; reading the loader source and `nm`-ing the dylib would have saved a third of the effort. Write the one-sentence premise and prove or disprove it first.
2. **Runtime is the only oracle; make the loop cheap.** Classify, symbolize every frame, keep a trap-restoring harness, and record symptom → cause → fix for every boot. Static-first, one boot per milestone.
3. **Snapshot before every write; know your rollback.** Targeted snapshots for small changes; delete newly staged files before restoring a merge; re-sign after any byte patch.
4. **Admit → lint → stage → boot → verdict.** Every gate has an explicit, written in-game checklist. **An in-game confirmation is the only closed state**; write "not verified" when it is true.
5. **Keep the manifest the single source of truth** (`mods.yaml`), and make tools write what they claim (admit/remove rewrite status atomically, only after the success condition). Adding a mod should be data, not code.
6. **Measure first, mod second.** Compute was never the bottleneck; runtime-only feedback and hypothesis count were. 14 crash→cause→fix cycles × 60–100 s per boot is the real cost model.
7. **Keep a decline log.** `data/compat_rules.json` and `data/db_corrections.json` hold the declined fixes *with their evidence and reason* so nobody re-breaks the tree. A considered non-change is a result.
8. **Fail closed; refuse the bandaid.** No trap stub (it would have "worked" while silently disabling 8 real hooks), no snap to a containing function, no faked `verified`. An `UNKNOWN` with a reason beats a guess.
9. **Do not widen a small fix into a big one.** A one-row address fix is one row; a probe is deleted when its gate closes (all the Virtual Atelier diagnostics were retired once VA worked). Dead code that no longer serves an open gate goes away.
10. **Test with the right weapon / procedure.** TMC "failed" because BurstFix weapons are single-mode by design and two config switches were off. Confirm the test can ever pass before concluding the mod is broken.
11. **Treat silent failure as a first-class outcome.** Split "hook never installed" from "installed but not firing" in every instrument, and log the first hit so the difference is visible.
12. **One writer per file; verify every report.** Re-run acceptance, read the artifacts, check what the report omitted; paste failures verbatim. Timebox approaches (2 attempts) and return findings rather than grinding.
13. **Batch verification.** For code: `cargo check` while editing, one full `cargo test --release` at the end; per-edit full builds caused a timeout. For the game: one boot settles one milestone, not three.
14. **Record what is not verified** in the same place as what is (the `mods.yaml` notes and the open-items list below). The next reader's trust depends on the record never overstating.
15. **Prefer platform mechanisms to forks.** Input Loader was ported plugin-less (it merges files; the engine already reads them) instead of reimplementing a DLL. MacWall's guards/rules/broker are one mechanism per class, applied to every mod.
16. **Write commit messages plain:** what broke, why, what the fix does, what is still open.

---

## 9. Open unknowns and deferred items

- **The lag case (cold-case built, not profiled).** Onset in the dense Kabuki market crowd, persisted across locations, cleared only by restart. Ranked: (1) NCA Lite + They Will Remember crowd-aggression cascade (NCA raises aggression/attitudes, not spawn counts); (2) engine crowd/AI pool saturation via induced mass combat; (3) mod-state leak (TWR's O(n) `NPCDataTable`, no cleanup on `SensorDevice.OnDetach`). Ruled out: thermal, memory pressure/jetsam, App Nap during play, guards. Measurement kit: `/usr/bin/sample` + `powermetrics` + RSS trace + fast-travel-away-while-degraded test; CET fps logger feasible. TweakXL remedy targets: `AIGeneralSettings.ReactionSystem.*`, `PreventionSystem.setup.maxCountPolice*`.
- **Stale ink objects — root cause unknown.** Guards #1/#2/#3 contain garbage-field ink objects (values like `0x6`, `0xd`, lock byte `0xb0`); why layer objects circulate in that state is open. Optional deeper fixes: upstream Codeware `WidgetBuildingService` ABI hunks (`GetLayer` return-vs-outparam, `SyncComponentHandle`); upstream `App::Destruct` teardown unsoundness (documented on the same RED4ext macOS port, fix disabled upstream because the offset is unproven on 2.5.0).
- **Framework-bump campaign** (held): TweakXL 1.12.x / ArchiveXL 1.28.x / Codeware 1.21.4 unlocks Cyberware-EX 1.7.0, Equipment-EX 1.3.1, Native Interactions 1.1.5.
- **In-World Navigation** DLL port (MEDIUM) — deferred; its hook hash must be derived.
- **CET:** `SharedTargetOwner` 2.3.1 RVAs; `Query` reports 1.38.0.
- **RegisterSpots / QuestPhase 2.5 layout validation** remains open (both fail-closed off on Apple).
- **Unproven / declined rows left on the record:** `InkSpawner_FinishAsyncSpawn 2698985195` (points at never-called twin `0x4aee2c0`), `Memory_PoolScript_vtbl 2:0x581b78` (hypothesis); two fail-closed `0x0` audio rows (`audio::PlayDialogLine`, `SoundComponent::OnStopDialogLine`) in all three plugins; CET's 3 pre-existing code-immediate Steam residuals (`TweakDB_Load` ×2, `PlayerSystem_OnPlayerSpawned`).
- **Upstream features not ported yet:** ArchiveXL `WorldWidgetLimitPatch`; NTFS-order file sorting; IesRaceFix (startup race); gpuguard FreezeWatch; `hook_preflight` prologue coverage (0/217, 0/157) — no wrong-function detector exists statically.
- **Mod-level open eyeballs:** `unlocked_attachments` physical scope/muzzle attach; the Options → Controls single-click rebind check (ITP + Mod Settings both wrap `OnRelease`); Mod Settings' `GetVars` C++ return type vs the script's `array<ref<ConfigVar>>`.
- **Console deferred:** TUI live image rendering / tile view; checked boot not reachable from the UI; media schema mapping beyond `mediaUrls`/`thumbnailUrl`; versions date column (fixture-only, the live `modFile` schema lacks dates).
- **Environment hazards still present:** synchronous CGEventTaps, a keyboard remap of the overlay key (backtick), the macOS F11 hijack.

---

## 10. Sources and further reading

| topic | file | what it gives you |
|---|---|---|
| The Codeware + CET campaign | `docs/JOURNEY.md` | 14 crash→cause→fix cycles (Appendix A), the false 111-anchor premise (§ 2), the cost model (§ 10), tool inventory |
| Reusable procedure for **any** Windows→macOS plugin | `docs/WINDOWS_TO_MACOS_PORTING.md` | the four plugin classes, the gate rule, three address spaces, build translation, mandatory loop, static-tool limits, pitfalls catalogue (§ 10), port checklist + definition of done (§ 11) |
| Which layer to fix in (and the case studies) | `docs/WINDOWS_TO_MACOS_PORTING.md` § 0 | layer 0 guards → layer 1 framework ports → layer 1.5 declarative rules → layer 2 the mod; the generic-only rule for guards; five worked cases |
| MacWall Gateway + the MACWALL-TUI console | `docs/MACWALL.md` | guards #1–#3, the script-data broker, `macwall.ini`, watchdog/no-nap, rule engine, admission pipeline, TUI screens, state files, dev commands |
| Clone-pair analyses | `docs/RE_NOTES.md` | the `AsyncSpawnFromLocal` dead twin and the `AttachWidgetTree` clone: one-instruction difference and caller enumerations |
| Addresses | `docs/ANCHORS.md` (+ `data/anchors.json`, `data/epic25_db.json`) | every verified anchor with notes; segment convention |
| Mod Settings port | `porting/modsettings/README.md` | Windows→macOS substitutions, reconstructed headers, address tables, correctness fixes, `Module.reds`, pad-capture mechanism in full |
| Per-port notes | `porting/codeware/README.md`, `porting/cet/README.md`, `porting/alwaysfirstequip/README.md`, `porting/extraiconics/README.md`, `porting/immersivetimeskip/README.md`, `porting/virtualatelier/README.md` | what each tracked diff/overlay/rule does and how to rebuild or re-apply it |
| The mod set | `mods.yaml` | per-mod zip, destinations, requirements, flags, `exclude:`, `stage_files:`, `pick:`, in-game gate, notes with the full history; `data/frameworks.json` = installed versions |
| Compatibility memory | `data/compat_rules.json` | rules, declined rules with evidence, invariants; `tools/macwall_rules.py`, `macwall_reconcile.py` |
| DB correction memory | `data/db_corrections.json` | audited corrections and declined candidates; `tools/db_fix.py` |
| Ported source | `porting/codeware/` (+ `codeware-epic25-mac.diff`), `porting/modsettings/`, `porting/cet/clipboard.patch`, `porting/macwall_gateway/`, `porting/alwaysfirstequip/`, `porting/extraiconics/`, `porting/virtualatelier/`, `porting/immersivetimeskip/` | the tracked diffs and overlays that reproduce every build |
| Scripts | `scripts/verify.sh`, `snapshot.sh`, `restore.sh`, `install_epic.sh`, `boot_test.sh`, `build_modsettings.sh`, `macwall.sh` | the gated entry points |
| Tools | `tools/` (each docstring encodes its contract and limits) | static gates, admission, navigation, Nexus index/media |
