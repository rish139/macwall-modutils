# Windows → macOS arm64: RED4ext Plugin/Framework Porting Playbook

For porting a Windows RED4ext plugin or framework to the **Epic Games Store macOS arm64
build of Cyberpunk 2077 2.5**. This is the reusable procedure distilled from the Codeware, CET,
ArchiveXL, Input Loader and Mod Settings work in this repository. Use it with
[`JOURNEY.md`](JOURNEY.md) (the Codeware/CET campaign trail),
[`LESSONS.md`](LESSONS.md) (the bug-class catalog). This file does not repeat the story; it
tells you what to do.

**Scope:** RED4ext C++ plugins, frameworks that ship their own address tables, file-only
"plugins", and data/native registration. It assumes the game already boots with RED4ext and
the Epic 2.5 DB.

## Conventions

| Term | Meaning |
|---|---|
| `seg:0xOFF` | Project address format. `1:` = `__TEXT` from `0x100000000`; `2:` = `__DATA_CONST` from `0x10775c000`; `3:` = `__DATA` from `0x107d34000`. For `1:` the offset is image-relative. |
| Epic 2.5.0 | `CFBundleVersion 5814786`, bundle `com.cdprojektred.cyberpunk.egs`, arm64, Mach-O UUID `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`, `__TEXT` base `0x100000000`. |
| DB | `data/epic25_db.json` → installed as `<game>/red4ext/bin/x64/cyberpunk2077_addresses.json`. Current state: **831 entries / 354 verified**, uuid `C2BDBD51…`, game version `2.5.0`. |
| Loader | NightCity 2.5 RED4ext loader 1.29.1. Store-neutral except for the DB UUID gate. |
| Steam RVA | An offset valid in the Steam binary. **Never copy one into an Epic build.** |

---
## 0. Porting philosophy — fix the layer you control, not the mod

This section explains when a fix belongs in the platform layers and when a mod-side shim is the right call.

When a Windows-authored Cyberpunk 2077 mod misbehaves on the Epic 2.5 macOS build, the first
instinct is to patch the mod. That is the wrong end of the stack: a patched mod is a fork you now
own, it breaks on the next upstream version, and it fixes only the one mod you happened to look at.
The toolkit instead fixes the layer below the mod — wherever that layer is one this project controls —
and leaves the mod's zip untouched.

This is what "mods install unmodified" means in practice: the installed files are the zip's own
files (plus, only where a mod's own code is genuinely broken, a declared shim staged by the
pipeline). Because nothing is hand-edited, a user can bring **any** mod through the same pipeline
— not only the handful that were patched by hand.

### The layers

Fix at the lowest layer that can express the fix, and only move up when the layer below cannot
own the problem.

| layer | what it is | what it owns | examples |
|---|---|---|---|
| **0 — MacWall Gateway guards** | The native guard host in `porting/macwall_gateway/` (see `docs/MACWALL.md`) | macOS-only native crashes and deadlocks in engine code, with generic predicates — never mod-specific logic | guard #1 `layerproxy-cleanup` (wardrobe-exit ink teardown), guard #2 `attach-controller-lock` (ink byte-lock deadlock → skip + log), guard #3 `layerproxy-dispatch` (stale-pair dispatch) |
| **1 — framework ports this project owns** | The macOS rebuilds of the frameworks: Mod Settings, Codeware, CET, ArchiveXL, Input Loader (`porting/modsettings/`, `porting/codeware/`, `porting/cet/`, `porting/archivexl/`, `tools/input_loader_mac.py`) | address tables, ABI shapes, enum ordinals, RTTI registration, script provisioning, input merging, archive scope and streaming blocks — the platform gaps that every mod depends on | `IType::FromString` ABI shim (`MacTypeFromString.hpp`), enum resolution through `CEnum` tables, `EConfigVarType` order, `Module.reds` generation, `RawInputBuffer::GetInputs()`, ArchiveXL 2.5 `.xl` archive scope + `SlotsReadGuard` |
| **1.5 — declarative rule transforms** | `data/compat_rules.json`, applied by `tools/macwall_rules.py` / `tools/macwall_reconcile.py` and run by `tools/macwall_admit.py` | evidence-gated transforms on the **staged** files of any matching mod — YAML flat escapes, line edits, invariants — each with an `expect` guard and a re-apply-safe match | `yaml-flat-escape.extraiconics-attachmentSlot`, `file-edit.immersivetimeskip-replace-timeskip` |
| **2 — the mod itself** | The mod's own code, only when the mod's code is genuinely broken on the game version | compile shims for a missing callee, excludes for an unresolvable module, a declared config switch | `porting/alwaysfirstequip/AlwaysFirstEquipShim.reds`; `inventory_adjustments_hub` `exclude:` of `darkFutureSupport.reds` |

### Two refinements

**1. Fix at the layer that OWNS the broken abstraction.** "The stack this project controls" is not the same as
"whichever layer is easiest to edit". A broken `IType::FromString` signature belongs to the SDK /
framework call boundary, so the fix is one shim used by every call site — not a per-mod workaround in
each mod that happens to parse a config value. A missing method inside a mod's own script belongs
to the mod, so it stays a mod-owned shim rather than being smuggled into a framework. When the
symptom and the owning layer disagree, find the owner first: the wrong-layer fix is how workarounds
accumulate.

**2. Layer 0 is generic-only.** A MacWall guard may not know which mod it is protecting. It is a
predicate over engine state (this weak-handle pair is unsound; this lock byte is dead; this object
is a layer class the proxy forwards to), it covers every caller that reaches that function, and it
is gated by the game image UUID. If a fix would have to know which mod the caller is protecting to be
correct, it does not belong in a guard — it belongs in the framework port, or in a declarative rule at layer
1.5, or in the mod at layer 2.

The file-level rule engine follows the same discipline: a rule has an `applies_when` predicate, a
grounded `status` (`open` / `declined`), an `expect` guard that refuses on unexpected input, and a
re-apply-safe match so admitting the same mod twice changes nothing. A rule that cannot be grounded
is recorded `declined` with its evidence instead of guessed.

### Case studies

All five are from this repository's history. Evidence lives in `data/compat_rules.json`,
`porting/*/README.md`, `mods.yaml` and `docs/LESSONS.md`.

#### Dark Future: remove the workaround once the layer below is fixed

While the Mod Settings port still called the game's `IType::FromString` with the Windows
`(instance, const CString&)` signature, the game read a garbage length argument and the first tick
took ~95 s. Dark Future needed a macOS-specific start-service workaround (`DFMacStartService.reds`
and an `onattach` patch to `DFMainSystem`) to initialise at all.

The real owner was the framework call boundary: on macOS the vtable `+0x78` method takes
`(instance, const char* text, uint32_t len)`. Once that ABI was fixed at the call boundary
(`MacTypeFromString.hpp`, used by every FromString call site), the first tick fell from 90–99 s to
3.1–3.5 s and Dark Future no longer needed anything: both workaround files were **deleted**, and
Dark Future 3.0.0 installs unmodified from its zip (`status: installed`).

Lesson: a mod-level workaround is a symptom of an unfixed layer. Fix the layer, then delete the
workaround — do not leave both.

#### Equipment-EX: four native patches failed; one generic guard solved it

The wardrobe-exit crash is native ink teardown: `InkLogicController_OnUninitialize` releases a
stale `ink::LayerProxy`. Four redscript-native attempts were tried against the mod's side of that
path — guard/reorder the call, skip widget teardown, skip the super call, a marker-only patch —
and every one still crashed. The crash is not in the mod's logic; it is in an engine helper that
receives a half-stale handle pair.

MacWall Gateway **guard #1 `layerproxy-cleanup`** validates each 16-byte weak-handle pair in
`1:0x4c7829c` and lets the original helper release whichever pair is sound. The four patch files
were **deleted**, and Equipment-EX 1.2.9 is installed on disk with its zip unmodified. Because the
guard sits at the engine helper, it covers every mod that reaches that teardown path, not just
Equipment-EX.

Lesson: when repeated mod-level patches fail, the owned layer is not the mod.

#### Extra Iconics: a hand-edited YAML recovery became a declarative rule

Extra Iconics' `ScyllaAndCharybdis.yaml` has four `!append` nodes whose `attachmentSlot` is a bare
flat. TweakXL validates appended records against its own reflection (`ExtraFlats`/`InheritanceMap`),
which does not know that field on the runtime class, so the nodes need the TweakXL escape hatch:
`$props: AutoFlats` on the node plus an explicit `TweakDBID("...")` value.

The working fix started life as a hand-edited recovery copy of the YAML
(`ScyllaAndCharybdis.staged.yaml`). That copy is **deleted**. The transform is now the declarative
rule `yaml-flat-escape.extraiconics-attachmentSlot` in `data/compat_rules.json` (class
`yaml_flat_escape`, action `flat_escape` with `props: AutoFlats`, `wrap: TweakDBID`): admission and
`macwall_reconcile.py --apply` run it right after the zip member is staged, so the mod installs
unmodified and a re-admit re-applies the escape instead of reverting it. Anything that depends on
the staged file sees the transform re-applied by the pipeline, not by memory.

The rule that does **not** exist is as instructive: renaming the key to `weaponAttachmentSlotID`
(RTTI's name) is recorded `declined` (`rtti-property-alias.attachmentSlot`) because TweakXL rejects
it at boot with `[ERROR] Unknown property` even though raw RTTI and `tweak_lint` alone accept it.

Lesson: an evidence-gated transform with an `expect` guard is the durable form of a one-off file
edit, and a considered non-fix stays on the record so nobody re-applies it.

#### Always First Equip: the mod's missing method stays the mod's problem

Always First Equip 2.2.3 calls `EquipmentBaseTransition.TryConsumeNeedFirstEquipDualWield`
(`alwaysFirstEquip.reds:1023`), which neither the mod nor the game 2.5.0 scripts define, so `scc`
fails with `UNRESOLVED_METHOD`. No framework owned a method that does not exist; the broken
abstraction is inside the mod's own code. So the shim (`porting/alwaysfirstequip/
AlwaysFirstEquipShim.reds`, adding the method and returning `false`) stays **mod-owned** — but it
is not installed by hand and not a forked zip. `mods.yaml` declares it on the mod's entry as
`stage_files`:

```yaml
    stage_files:
      - from: porting/alwaysfirstequip/AlwaysFirstEquipShim.reds
        to: r6/scripts/zz_modkit_compat/AlwaysFirstEquipShim.reds
```

`macwall_admit.py` resolves the declaration before it snapshots, includes the destination in the
targeted pre-apply snapshot, copies it atomically next to the zip members and lists it in the
admit report; `macwall_remove.py` reads that list, so removing the mod deletes the shim too (and
recompiles, since it is a `.reds` under `r6/scripts/`). The declared cost is recorded: no forced
first-equip when a dual-wield pair forms.

Lesson: layer 2 is still declarative. If the mod's own code is genuinely broken, the shim is
declared in the manifest and staged by the pipeline — never hand-copied.

The manifest keys are the admission contract: `exclude:` drops a zip member, `stage_files:` adds a
repo-owned file, and `pick:` selects top-level FOMOD option folders (the prefix is stripped before
the path mapping, everything else is skipped, and the zip stays unmodified).

#### Immersive Timeskip: an author-sanctioned switch is a rule, not a fork

Immersive Timeskip 2.2.3 ships its own config switch, with the author's comment
(`r6/scripts/ImmersiveTimeskip/Config.reds:4-5`): *"Replace false with true if you want to replace
vanilla timeskip menu as well"*. With the switch on, the hub menu's **Skip Time** button opens
Immersive Timeskip's menu, so a controller needs no hotkey (a pad hotkey would collide with
vanilla Exploration and VehicleDrive bindings; see `porting/immersivetimeskip/README.md`).

The edit is the declarative rule `file-edit.immersivetimeskip-replace-timeskip` in
`data/compat_rules.json` (class `file_edit`, one anchored line replacement):

```reds
public static func ReplaceIngameTimeskip() -> Bool = true
```

Admission re-applies it after staging, so the mod installs unmodified and a re-admit re-applies
the switch instead of reverting it; the rule matches nothing once the line reads `true`. The
mod's comment line and every other byte of `Config.reds` (CRLF endings included) are untouched.

Lesson: when a mod already exposes a sanctioned switch, flipping it is a one-line rule — the
lightest possible layer-1.5 fix, and it stays a rule instead of a remembered manual edit.

### Why this matters (the payoff)

- **Mods install unmodified.** Every case above ends with the zip's own files staged — nothing
  hand-patched, no forked copies to maintain. Users can bring mods this repository has never seen
  through `tools/macwall_admit.py`, and the guards and rules apply to them automatically.
- **Fixes generalize.** One guard covers every mod that reaches the engine helper; one rule class
  covers every mod with that YAML flat; one framework fix (the `FromString` ABI) removed a
  workaround from a mod that had nothing to do with Mod Settings' source.
- **The stack gets more capable, not more exceptions.** Workarounds are deleted when the layer
  below is fixed; declined fixes stay on the record with their evidence.

### Where the evidence lives

- `data/compat_rules.json` — every rule, every `declined` decision with its reason, the
  evidence-gated `expect` guards.
- `porting/*/README.md` — the per-port notes: `porting/modsettings/README.md`,
  `porting/codeware/README.md`, `porting/cet/README.md`, `porting/archivexl/README.md`,
  `porting/hudpainter/README.md`, `porting/alwaysfirstequip/README.md`,
  `porting/extraiconics/README.md`, `porting/immersivetimeskip/README.md`,
  `porting/virtualatelier/README.md`.
- `docs/LESSONS.md` — the technical lessons and bug-class catalog behind the layering.
- `docs/MACWALL.md` — the gateway reference (guards, broker, rule engine, admission pipeline).

### Current stack and 2026-12-19 ArchiveXL/HUD Painter work

The installed stack is RED4ext 1.29.1 plus eight framework plugins — TweakXL 1.11.4,
ArchiveXL 1.27.4 (macOS port, `porting/archivexl/`), Codeware 1.21.2, CET 1.38.1, Mod Settings
0.2.30, MacWall Gateway 1.5.1, RedData 0.11.1, RedFileSystem 0.16.1 — with 0 attach failures and
`data/frameworks.json` unchanged. The address DB is **831 entries / 354 verified** (Epic 2.5.0,
build 5814786, UUID `C2BDBD51…`). The manifest holds 61 entries: **58 installed** (56 mods + 2
dependency framework plugins), **0 staged**, **3 deferred**; the TUI hides the 2 dependency
frameworks and presents **59 mods: 56 installed + 3 deferred**. Of the 56 installed mods, **50
run with their own files untouched** (18 need no fixes, 26 needed framework/port fixes, 6 only
installer-side handling: `dark_future`, `trigger_mode_control`, `limited_hud` and `custom_quickslots` input XML merge, `icy_frost`
FOMOD option pick, `companion_voice_lines` an archive outside the usual folder); **6 changed**: `always_first_equip` (added shim script), `extra_iconics` (one
YAML rewritten by compat rule), `immersive_timeskip` (one `Config.reds` line by rule),
`immersive_first_person` and `immersive_third_person` (Windows DLLs excluded; optional native
features absent), and `inventory_adjustments_hub` (optional `darkFutureSupport.reds` excluded).
The 2 dependency framework plugins replace their Windows DLL with our native port.

**ArchiveXL macOS port (`porting/archivexl/`, tracked diff `archivexl-epic25-mac.diff`).** The
2.5 mod-archive scope (`ArchiveScope` Mod = 6) makes `.xl` discovery work; the 2.5
`worldStreamingSector`/`worldCompiledSector` layout is RTTI-validated in `PatchSector`, with the
`StreamingSector_PostLoad` hook at `1:0x4aaa3d0` (DB correction 3972601611). Streaming-block
merging is **ON by default** (`ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out); the block-merge
write matches 2.5 RTTI and restores the world content of 14 block mods (Weeee slide, Dark Future
worldbuilder, Deceptious mods…). The macOS log writer now flushes INFO/DEBUG lines (crashes used
to erase them).

- **Save-load crash (proven):** the port's node deletion swapped a dummy `worldStaticMeshNode`
  into the setup of a cooked mesh node (Weeee #1390 `test_glass_megabuilding`, innerNodeIndex
  495); the cooked-mesh instance read the dummy's `meshAppearance` CName ("default", FNV1a64
  `0xebada5168620c5fe`) as a pointer → SIGSEGV at `Cyberpunk2077+0x49d03bc`. **Not RegisterSpots**
  (the crash recurred with it off), and **streaming blocks were never the cause**. Fix: never
  swap nodes for cooked/instanced types; `HideNodeSetup` (setup scale 0, Z −2000),
  `HideCookedMeshInnerNode` (clears the inner record's mesh path; the engine skips attaching),
  `HideInstancedMeshInnerNode` (zeroes the per-instance RenderProxyTransform scales via
  transformRanges). Weeee's wall and glass are hidden; confirmed in game.
- **Equipment-EX wardrobe freeze (proven):** same-thread self-deadlock — the game write-locks the
  owner's `gameAttachmentSlots` byte lock (+0x100) and, while holding it, calls GetSuffixes;
  ArchiveXL's inner-sleeves check (`IsVisualTagActive` → `FindSlotData`) waits on that lock
  forever. Only inner-torso families with the inner-sleeves suffix froze. Fix: `SlotsReadGuard`
  try-acquires a reader without waiting; if write-locked, skip the check and keep the game's
  suffix (`[axl] visual-tag check skipped`). Confirmed in game.
- **Still fail-closed OFF** (unverified 2.5 layouts; installed consumers: Dark Future and They Will
  Remember, whose 30 quest entries are not loaded, effect in play not confirmed): `QuestPhase`
  (`ARCHIVEXL_MAC_QUESTPHASE=1`) and `AIWorkspotManager::RegisterSpots`
  (`ARCHIVEXL_MAC_SPOTS_HOOK=1`). Bisect gates: `ARCHIVEXL_MAC_NO_EXTENSIONS`,
  `ARCHIVEXL_MAC_NO_SECTOR_HOOK`.

**HUD Painter (`porting/hudpainter/`).** RedData + RedFileSystem are native ports; Codeware
MacNames (incl. 94 MainColors keys), service-state persistence and vault pools are in place.
HUD Painter runs with no repo-owned script: its zip is untouched and it relies on those
framework/port fixes. Importing styles copy resolved `MainColors.*` values when compiled
(`0x104cf9084`) and never refresh them, so a preset change through Apply reaches them only
after a restart (the next launch applies the active preset fully at boot). The importer fix
(`zz_HudPainterImporters.reds` + `importers.json`, 97 styles) was retired 2026-12-20 — an A/B
test with the `FROST WHITE PURPLE` preset active showed no visible difference at boot — and is
kept, uninstalled, in `porting/hudpainter/archive/`. New user-confirmed preset
`FROST WHITE PURPLE.json` (in `porting/hudpainter/` and `r6/storages/HUDPainter/`): Icy Frost
with blue/cyan → soft lavender-white, Active*/accent keys → purple. Unpaintable by design:
literal-colour `buttons_pause_menu.inkstyle` and `common_button.inkstyle`;
`base_buttons.inkwidget`'s keyboard indicator binds nonexistent `MainColors.MindBlue`.

**Open items:** CET `SharedTargetOwner` 2.3.1 RVAs and `Query` reporting 1.38.0; dense-crowd lag case;
In-World Navigation arm64 DLL port;
framework-bump campaign (TweakXL 1.12.x / ArchiveXL 1.28.x / Codeware 1.21.4) for Cyberware-EX
1.7.0, Equipment-EX 1.3.1 and Native Interactions; `RegisterSpots`/`QuestPhase` 2.5 layout
validation; guard #2 (`attach-controller-lock`) attach path unverified in the latest boots (0
hits/timeouts) — verify on a TWR-tab repro (`docs/MACWALL.md`).

## 1. When to use this playbook + prerequisites

Use it when all of these are true:

- You have a Windows RED4ext plugin/framework (`.dll`, source, or both) that works on
  Cyberpunk 2077 2.5 on Windows.
- The target is the **Epic macOS arm64 2.5 build** above.
- You need it to load through RED4ext, attach hooks, register natives/data, and/or produce
  assets that the engine consumes.

Do **not** use it to port an arbitrary Windows binary that is not a RED4ext plugin. Input
Loader is the cautionary example: its `.dll` is PE32+ and cannot load; its useful mechanism
was file generation, so it became a Python tool instead.

### Prerequisites

| Item | Requirement |
|---|---|
| Machine | Apple Silicon Mac, recent macOS/Xcode. |
| Package managers | `cmake`, `ninja`, Homebrew (`freetype`, `libpng` for Codeware/CET builds). |
| Python | Python 3 with `lief`, `numpy`, `msgpack`, `capstone` (for `tools/image_index.py`). |
| Game | Epic 2.5.0 at `/Users/Shared/Epic Games/Cyberpunk2077` (override with `GAME` or `GAME_DIR`). |
| Loader | `<game>/red4ext/RED4ext.dylib` (1.29.1) + `red4ext/bin/red4ext_plugin_check`. |
| DB | `data/epic25_db.json` installed at `red4ext/bin/x64/cyberpunk2077_addresses.json`. UUID must match the binary. |
| SDK | `codeman101/RED4ext.SDK-macos` (the macOS SDK fork used for the recorded builds); SDK headers/tables must support the macOS plugin ABI. |
| Toolchain assets | `red4ext_plugin_check`, `codesign`, `otool`, `nm`, `c++filt`, `dwarfdump`, `file`. |
| Safety | A snapshot of the working game-side state: `scripts/snapshot.sh`; restore with `scripts/restore.sh` and `boot_test.sh`'s trap restore. |

The recorded loader bundle is the standard Codeware **v0.3.0** macOS arm64 package; its
loader-staged artifacts are the reference for the "carries its own address table" case.

### Non-negotiable constraints from the project

- **Epic only, no Steam binary.** There is no Steam oracle to diff against.
- **Stay on 2.5.0.** Do not port the invalid 2.3.1 template/DBs; only 2/166 addresses were
  real function starts.
- **Never overwrite `r6/cache/final.redscripts`.** Use `-scriptsBlobPath` and a modded cache.
- **A verified-but-wrong anchor is worse than an unverified one.**
- **`plugin_check OK` only means flags are set, not that offsets are correct.**
- There is no Epic Windows build to borrow addresses from (none exists in legendary or Heroic), no
  Steam-binary shortcut applies to Epic, and no Time Machine/Stash/old Epic data exists to mine —
  every Epic address must be derived.

---

## 2. Step 0 — Recon (before any code)

Answer one question first: **what does this plugin actually do at runtime?** The answer
determines the entire port. Do not start reading source or patching bytes until you have
classified it.

### The four runtime classes

| Class | What it looks like | How addresses are resolved | Does the DB gate matter? |
|---|---|---|---|
| **(a) Loader-DB resolver** | `UniversalRelocFunc`, `UniversalRelocPtr`, `RawFunc`, `Raw::`, `REGISTER_HOOK_HASH` | `RED4ext_ResolveAddress` reads `cyberpunk2077_addresses.json`; only `"verified": true` entries resolve; others return 0 | Yes. Only **DB-present, unverified** hashes are counted. |
| **(b) Own embedded Steam-RVA tables** | Codeware `MacRows`, SDK `macOSAddressTable`, `MacSupport.cpp` `g_pools`, CET `MacVault` / `CetSdkRows` / baked `OpcodeHandlers` | `Red::MacGameBase() + SteamRVA`, or dlsym + expected-RVA checks | No, or only cosmetically. The plugin reads its own table; the DB cannot fix it. |
| **(c) Pure file producer** | Input Loader: paths, XML merge, `CreateFileW`/`WriteFile`, no hook framework | None at runtime; it writes files the engine already knows how to read | No. |
| **(d) Data/native registration** | RTTI registrar, `Red::TypeInfoRegistrar::RegisterDiscovered`, `sdk->scripts->Add`, `ArchiveXL::RegisterArchive`, native ctor registration | Registration APIs; may also include (a) or (b) for hooks | Depends on the hook part; registration itself is not an address gate. |

Real classification results:

- **Codeware 1.21.2** — (b). `nm`/`strings` showed `Support::MacAddressResolver`,
  `MacRows()`, `Mac::Install*`, exported `_codeware_mac_*`, and **zero** occurrences of
  `RED4ext_ResolveAddress`, `cyberpunk2077_addresses.json`, or `RED4EXT_SDK_ADDRESS_DB`.
  `UsesLoaderAddresses=false`.
- **CET 1.38.0** — (a) + (b). It uses the DB resolver for some hooks (its 14 hashes grew the
  DB to 351) but still bakes `MacAddresses.hpp`, `MacVault.cpp` rows, and `OpcodeHandlers`.
- **Input Loader** — (c). Windows `input_loader.dll` is PE32+; `strings` shows `r6/input`,
  `r6/cache`, `input_loader.ini`, `CreateFileW`, `WriteFile`, and no MinHook/Detours/hook
  code. The engine binary already contains `Player/Input`, `InputContextFile`,
  `InputMappingFile`, `inputUserMappings`, `inputContexts`.
- **Mod Settings** — (d), with hash hooks. In-tree Windows source has `DllMain`, `Main`,
  `GetModuleFileNameW`, `MAX_PATH`, `wchar_t`, `REGISTER_HOOK_HASH`,
  `UniversalRelocFunc`, `ModModuleHookHash`, `Red::TypeInfoRegistrar::RegisterDiscovered`,
  `sdk->scripts->Add`, and `ArchiveXL::RegisterArchive`. It is the template for a
  plugin that is both a native/RTTI registrar and a hash-hook consumer.

### Recon commands

```bash
GAME="${GAME:-/Users/Shared/Epic Games/Cyberpunk2077}"
PLUGIN="$GAME/red4ext/plugins/<name>/<name>.dylib"   # or the staged Windows dylib

file "$PLUGIN"                                  # Mach-O arm64? PE32+? wrong arch is a stop sign
nm -m "$PLUGIN" | c++filt | grep -E 'RawFunc<|UniversalReloc(Func|Ptr)<|UniRelocFunc<|HookHandler<|Raw::|REGISTER_HOOK'
strings -a "$PLUGIN" | grep -E 'RED4ext_ResolveAddress|cyberpunk2077_addresses|RED4EXT_SDK_ADDRESS_DB|MacRows|MacAddressResolver|macOSAddressTable|g_pools|PoolStorageProxy|OpcodeHandlers|MacVault|r6/|CreateFileW|WriteFile'
"$GAME/red4ext/bin/red4ext_plugin_check" \
  "$GAME/red4ext/bin/x64/cyberpunk2077_addresses.json" "$PLUGIN"
```

Read the **first line** of `red4ext_plugin_check` output, not just its exit code:

- `carries its own address table; the database check does not apply` → class (b) or a
  self-resolving mix. Adding DB anchors will not make the plugin work.
- `REFUSE — N unverified addresses` → the loader gate applies (class a, or a plugin that
  references the resolver).
- `OK` → flags/gate satisfied; still not proof that offsets are right.

### Recon output to record

Before writing code, write these five lines in your notes:

1. Class: (a) / (b) / (c) / (d), with evidence.
2. Every address table or resolver found (names, file offsets if known).
3. Whether `UsesLoaderAddresses` is true/false, and the `plugin_check` first line.
4. What the plugin does at runtime (hooks, registers, writes, loads assets).
5. What would prove it works in one boot (log line, service init, menu, input merge, etc.).

---

## 3. Step 1 — Prove the premise

The single most expensive mistake in this project was a **false premise**: the plan assumed
the standard Codeware read the RED4ext DB, so the task was framed as deriving 111 anchors. In fact the
standard Codeware carries its own Steam-2.5 tables. Marking DB entries verified satisfied a
loader gate that had no effect on what the plugin actually called. This cost roughly the
first third of the effort.

### The gate rule (read the loader source, not the plan)

From the vendored loader (`upstream/red4ext-codeman101`) and confirmed by behavior:

- `UnresolvedAmong` counts **only hashes that are present in the DB and not verified**.
- A hash **absent** from the DB passes the gate but `Resolve()` returns 0.
- `PluginRequirements::UsesLoaderAddresses` **skips the DB check entirely** for plugins that
  do not reference the loader's resolver.
- The installed NightCity 1.29.1 loader always applies the DB gate (it lacks the
  "carries its own table" skip). `RED4EXT_ALLOW_UNVERIFIED_ADDRESSES=1` dropped a Codeware
  refusal from 111 to **23**, exactly the DB entries with an explicit zero offset.

Short version:

> **Gate rule: DB-present-unverified only.** Proving the gate passes is not proving the
> plugin can resolve an address. For a self-resolving plugin, "verified" in the DB is
> cosmetic.

### Checklist: verify what the dylib really reads

- [ ] `strings` finds **no** `RED4ext_ResolveAddress`, no `cyberpunk2077_addresses.json`, no
      `RED4EXT_SDK_ADDRESS_DB` → it does not read the DB.
- [ ] `nm -m | c++filt` finds `MacRows`, `MacAddressResolver`, `MacGameBase`, `MacInstall*`,
      `PoolStorageProxy`, `OpcodeHandlers`, or a `*Vault` table → it has its own tables.
- [ ] `red4ext_plugin_check` says "carries its own address table" → the DB gate is not the
      problem.
- [ ] Read `UsesLoaderAddresses` and `UnresolvedAmong` in the loader source; do not infer
      the rule from a log line.
- [ ] Run the empirical test: install with an honest DB and `ignored = []`. If it initializes
      and then crashes, it is resolving its own addresses. If it refuses before load, the
      gate is the immediate blocker.
- [ ] Separate the two tasks in your plan: **(1) satisfy the loader gate** and **(2) replace
      every embedded Steam RVA**. Task 1 alone is not the port.

If the premise is "it uses the DB", prove it with the four checks above. If it is false,
stop optimizing the DB and go to the plugin's tables.

---

## 4. Step 2 — Choose the path: binary-patch vs source rebuild

Do not choose by preference. Choose by what is available and what must change.

### Decision table

| Condition | Prefer | Why |
|---|---|---|
| Source available and has a macOS CMake/xmake path that builds an arm64 `.dylib` | **Source rebuild** | Regenerate tables from verified Epic anchors; no signed-byte surgery; reproducible. |
| Source available but Windows-only build system / MSVC projects | **Port the build to CMake**, then rebuild | Rebuilding is cleaner than patching, but the build system is the work. |
| Source unavailable, or upstream mac branch is broken and not fixable quickly | **Binary patch** | Locate tables/sites with `struct`/disassembly, rewrite only offset/imm fields, re-sign. |
| Few fixed tables and a handful of code sites | **Binary patch** | `tools/patch_codeware_macrows.py`, `patch_codeware_rvas.py`, `patch_codeware_gameinstance.py`, `build_codeware_epic.py` are the working pattern. |
| Many tables, many hooks, or long-lived maintenance | **Source rebuild** | Binary patching does not scale and leaves a signed artifact with no source of truth. |
| You need to learn the table shape first | **Hybrid** | Patch/prove with a copy, then rebuild from source with the derived Epic rows. |

### Binary-patch path

Used first for Codeware to locate and validate the MacRows table:

- Read the Mach-O sections, find the fixed table, rewrite only the offset fields.
- Rewrite MOVZ/MOVK imm16 fields only; never change instruction count or code size.
- Assert round-trips: every patched row/site decodes to the intended Epic offset; no patched
  site keeps its Steam value; unresolved rows/sites are byte-identical.
- **Re-sign after every byte patch**: `codesign --force --sign - <out>`.
- If you must preserve the original signature size, reuse the input identifier:
  `codesign --force --sign - -i <identifier> <out>`.

Pitfalls: patching signed `__TEXT` invalidates the CodeDirectory (kernel SIGKILL on the
modified page); table shape assumptions; data-vs-BSS rows; a new table discovered on every
boot; no DWARF for symbolization.

### Source-rebuild path

Used for the shipped Codeware and CET artifacts:

- Fetch the macOS-capable branch and the matching macOS SDK.
- Populate vendored deps (`vendor-mac`: luajit2, imgui, sol2, nlohmann/json, hopscotch-map,
  stb, TiltedCore; or let Codeware's `macos/PortableDeps.cmake` FetchContent them).
- Regenerate the source's address tables (MacRows / `MacSdkRows.inc` / `MacAddresses.hpp` /
  `MacVault.cpp` / SDK overlay) with Epic offsets.
- Build with CMake/Ninja, then **ad-hoc sign** the result.

Pitfalls: branch/tag mismatch (CET's tag failed the `^v?X.Y.Z` CMake check; fix with an
annotated local `v1.0.0` tag), missing deps, Homebrew deployment-target warnings, SDK overlay
row shadowing (see § 10), and the fact that a successful build still ships every stale table
you did not patch.

### Commands used for the two recorded rebuilds

Codeware (source `codeman101/cp2077-codeware`, branch `mac-v1-1.21`; SDK
`codeman101/RED4ext.SDK-macos`):

```bash
cmake -S upstream/codeware-codeman101/macos -B build/codeware-src -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DRED4EXT_SDK_DIR="$PWD/upstream/RED4ext.SDK-macos" \
  -DCODEWARE_DIR="$PWD/upstream/codeware-codeman101" \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=15.5
cmake --build build/codeware-src -j 10
codesign --force --sign - build/codeware-src/Codeware.dylib
codesign -v build/codeware-src/Codeware.dylib
```

CET (source `codeman101/CyberEngineTweaks`, branch `macos-upstream`; the SDK overlay is
patched **after configure and before build**, then re-patched after any re-configure):

```bash
cmake -S upstream/cet-codeman101/macos -B build/cet-build -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DMAC_REPOS="$PWD/upstream" \
  -DRED4EXT_SDK_DIR="$PWD/upstream/RED4ext.SDK-macos" \
  -DCODEWARE_DIR="$PWD/build/codeware-src" \
  -DCET_VENDOR_MAC="$PWD/upstream/vendor-mac" \
  -DHOMEBREW_PREFIX=/opt/homebrew \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=15.5 \
  -DCMAKE_SHARED_LINKER_FLAGS="-Wl,-exported_symbols_list,$PWD/build/cet-exports.txt"
# rewrite the generated SDK overlay (sdk-overlay/RED4ext/Relocation-inl.hpp) with Epic rows
# after every configure, before the build (30 rows rewritten for the overlay used here)
cmake --build build/cet-build -j 10
codesign --force --sign - build/cet-build/cyber_engine_tweaks.dylib
```

---

## 5. Step 3 — Address model

Epic modding here is not one address space. It is three, and fixing one does nothing for the
others.

### The three address spaces

| Space | Owner / where | Format / mechanism | How it fails |
|---|---|---|---|
| **1. RED4ext DB** | `<game>/red4ext/bin/x64/cyberpunk2077_addresses.json` | `seg:0xOFF`, `verified` flag, UUID gate (`strict_version_check` compares the DB's stored UUID against the running image's UUID); resolver returns 0 for absent/unverified | "could not be attached", unresolved hash, plugin refuses gate |
| **2. Plugin embedded tables** | Inside the plugin/source: MacRows, SDK `macOSAddressTable`, `g_pools`, `MacVault`, baked `OpcodeHandlers` | `MacGameBase() + SteamRVA`, dlsym + expected RVA, static arrays | Crash at runtime in the init path; the plugin "loads then dies" |
| **3. SDK overlay** | Generated build-tree header, e.g. `sdk-overlay/RED4ext/Relocation-inl.hpp` | Injected rows after an anchor; earlier rows win by first-match | Wrong function for a hash; RTTI/resource/script crashes |

Address derivation for space 1 does not touch space 2 or 3. Codeware had **MacRows (139
rows) + SDK table + 20 `g_pools` + `Handle_ctor` + `OpcodeHandlers` + `CStack_vtbl` +
`ResourceDepot` + `Memory_Vault` OOM**; CET had **`MacAddresses.hpp` + `MacVault` (35 rows) +
`OpcodeHandlers` + 4 stale non-`__TEXT` rows + 14 DB rows**. Enumerate every table before declaring
victory.

Encoding detail: a MacRows row stores `<u32 hash, u32 pad, u64 image RVA>`. A segment-1 row
takes the Epic `__TEXT` offset directly. A segment-3 data row is represented as
`0x7D34000 + seg3_offset` (the `__DATA` RVA base). Rows with no representable Epic offset
stay byte-identical rather than being zeroed.

### Deriving exact Epic addresses

| Evidence | Tool | What it proves |
|---|---|---|
| Unique string xref | `python3 tools/image_index.py strings "<needle>"`; `tools/armxref.py` | ADRP+ADD/LDR reference → candidate function start. |
| Direct call graph | `python3 tools/image_index.py callers|callees 1:0xOFF`; `tools/callgraph.py` | Which function calls / is called by a verified anchor. |
| RTTI / ctor registration | `tools/oracle_rtti_walk.js`, `tools/rtti_join.py` | Class/function name, `regIndex`, handler slot; pairs native names to registration order. |
| Exported symbols | `nm -m <dylib>` piped to `c++filt` | Exact `red::memory::PoolStorageProxy<Pool>::*` RVAs for `g_pools`. |
| Cluster delta | `tools/derive_remaining.py`, `tools/derive_rows_remaining.py`, `tools/derive_last4.py` | Candidate near a verified anchor when layout is preserved. |
| RE docs / prologues | `tools/re_docs.py` | Documented prologue bytes, Steam offsets, vtable slots, registration notes. |
| Runtime resolver oracle | `tools/oracle_resolver.js` | Real `(hash, caller, result)` from `RED4ext_ResolveAddress` in one boot. |
| Plugin symbol spec | `tools/codeware_spec.py` | Hash → exact C++ signature → owning service, including function-vs-data split. |
| Authoritative row merge | `tools/resolve_rows.py` | One verified answer per MacRows hash; refuses non-exact/non-seg1 code rows. |

Known-good and known-wrong examples to calibrate against:

| Symbol | Wrong | Right | Lesson |
|---|---|---|---|
| `CRTTISystem_Get` | `0x10B3B18` / `0x10B3CAC` | `1:0x19EA214` | The containing function is not the guarded singleton getter. |
| `TTypedClass_IsEqual` | `1:0xf611f8` | `1:0xf611e8` | `0xf611f8` is mid-function. |
| `CBaseFunction_InternalExecute` | `1:0x19d0444` | `1:0x19d07bc` | The native body is not the wrapper TweakXL calls; wrong choice crashed `TweakContext`. |
| `Handle_ctor` (hash 3121353053) | `0x19CDE68` | `1:0x195E724` | The near delta was not a ctor. |
| `TweakDB_Init` | `1:0x3567648` | `1:0x1195010` | Reset/load routine vs init lambda. |
| `InkSpawner_FinishAsyncSpawn` | TEMP `1:0x4aee2c0` | `1:0x4d10f70` | The never-called twin was a stub; the real Epic function exists. |

Per-cluster deltas are usable only where the layout is provably preserved. Recorded
examples: CClass `+0x936370`, ISerializable `+0x936568`, IScriptable `+0x93397c`, script
module `+0x936800`, low helpers `-0x10`, job `-0x2F0C10`, ink sub-clusters
`+0x9AFED4/0x99AD60/0x9A81DC/0x9A7EE8`, charcustom `-0x2C0930C/-0x2C091F4/-0x2C090C0`,
entity `+0x20F3300` (EntityTemplate `+0x20F311C`). There is **no global Steam→Epic delta**;
drift is per module.

### Validation gate

- [ ] The candidate is an **exact `LC_FUNCTION_STARTS` entry**:
      `python3 tools/image_index.py funcstart 1:0xOFF`.
- [ ] Size is `>= 16`, unless it is a documented branch thunk
      (`b <target>`, word `0x14000000 | imm26`).
- [ ] Identity is confirmed: prologue, callers, vtable slot, RTTI name, exported symbol, or a
      verified anchor.
- [ ] It is **not** a Steam RVA, not a containing function, and not a mid-function address.
- [ ] Set `"verified": true` **only after a behavior boot** proves the role. Static exactness
      alone is not verification.

**Never** copy a Steam RVA. Use the Steam DB for names, hash lists, Steam offsets, relative
order, and cluster positions — not for target offsets. The 2.3.1 Epic template is invalid
(2/166 real starts); the June `red4ext.tar`/`source_repos` DBs were 0/134 and 0/126.

### Static tooling: what it proves and what it cannot

The static gates catch most Steam-residual classes in under a second, but none of them can prove
a target is the *right* function. Know the limits before trusting a PASS:

| tool | proves | cannot prove |
|---|---|---|
| `tools/table_lint.py` | every baked row/constant is segment-valid, an exact `LC_FUNCTION_STARTS` entry (≥16 B), not a Steam residual; flags `db-disagreement` between a baked row and the DB | whether the row is the *right* function (mutation-tested: one injected row → exactly one FAIL) |
| `tools/hook_preflight.py` | hook targets valid, DB disagreement, documented prologue match | prologue evidence existed for **0/217** hooks on Codeware and **0/157** on CET — it cannot detect wrong-function substitution |
| `tools/plugin_loadcheck.py` | layer 1: arch, minos, codesign, every undefined symbol resolvable from the images visible at `dlopen` time (authoritative) | layer 2 (a real `dlopen` in a child process) is informational only — no engine, so a crash there means nothing; never a verdict |
| `tools/plugin_triage.py` | address-resolution mechanism, baked tables, undefined imports, a risk-ordered worklist | correctness |
| `tools/golden_oracle.py` | regression against an artifact that booted | correctness — "same as what worked" passes a wrong-but-working value by design |
| `tools/preflight.py` | orchestrates the above as subprocesses with real exit codes; `SKIP:reason` is never `PASS` | anything new (it re-implements no check) |
| `tools/score_candidates.py`, `tools/sig_scan.py` | candidate ranking for review, with tiers | **never an accept path.** The 60.8 % leave-one-out score is inflated by circularity; on a biased holdout 4/24 were recovered; a blind from-scratch re-derivation of 15 verified anchors produced 4 derivations, 11 failures and 2 disagreements (both resolved in the DB's favour on re-check) |

Two more facts to remember:

- **Anchor provenance is mostly undocumented.** Of 354 verified anchors, only 113 (31.9 %) have any
  artifact naming a derivation method; 241 (68.1 %) are `unknown`; 136 are byte-identical to the
  Epic 2.3.1 seed (carry-over, not discovery); and 78 of 139 MacRows rows were filled "from the
  anchors", which is circular. Measure recall honestly or not at all.
- **Scanner alignment trap:** the SDK's `macOSAddressTable` is only 8-byte aligned inside
  `__TEXT,__const`, so a 16-byte grid scan misses the canonical table and finds only its per-TU
  copies. Scan both alignments.

**Policy:** the scorer is a candidate ranker with tiers for human review. It is never an
auto-accept path. A confident number from a biased set is worse than no number.

---

## 6. Step 4 — Windows→macOS code port

### Windows API substitutions

| Windows | macOS / RED4ext replacement | Notes |
|---|---|---|
| `DllMain(..., DLL_PROCESS_ATTACH, ...)` | `RED4EXT_C_EXPORT bool RED4EXT_CALL Main(PluginHandle, EMainReason, const Sdk*)`; handle `EMainReason::Load` / `Unload` | Keep `DllMain` out of the macOS build; move init to `Load`. Provide `Query` and `Supports`. |
| `GetModuleFileNameW(aHandle, ...)`, `GetModuleHandle(nullptr)` | `dladdr` / `_dyld_get_image_name` / the plugin handle; `std::filesystem::path` | `MAX_PATH` → `PATH_MAX`; do not assume a wide path. |
| `wchar_t`, `std::wstring`, `%ls` | UTF-8 `char`, `std::string`, `std::filesystem::path` at the OS boundary | Convert at the boundary; keep internal engine strings as the SDK requires. |
| `__declspec(dllexport)` / `__declspec(dllimport)` | `RED4EXT_C_EXPORT` / normal declaration | Also use an exported-symbols list if the linker would hide entry points. |
| `WINAPI`, `__stdcall` | `RED4EXT_CALL` (or no annotation) | Must match the SDK's function-pointer types. |
| `windows.h`, `TlHelp32.h`, `EnumProcessModules`, `PE` scanning | `dlopen` / `dlsym` (`RTLD_MAIN_ONLY` where the game owns the symbol), Mach-O APIs | A Windows module walk has no macOS equivalent. |
| `CreateFileW`, `WriteFile`, `MoveFile` | `std::ofstream`, `std::filesystem::copy_file` / `rename` | For file-only plugins, this may be the whole port. |
| `CreateThread`, `_beginthreadex` | `std::thread` / pthread | |
| `GetTickCount`, `QueryPerformanceCounter` | `std::chrono` | |
| `VirtualProtect`, `FlushInstructionCache` | `mach_vm_protect`, `sys_icache_invalidate` | Only if you truly patch code at runtime; prefer build-time tables. |
| `MessageBox`, registry, `HKEY` | `sdk->logger`, config files | Do not add a UI/registry dependency. |
| Windows SEH / `__try` | C++ exceptions/signal handlers | Behavior differs; do not assume SEH semantics. |

### Build-system translation

| Windows | macOS |
|---|---|
| `cpcmake` / `xmake` / MSVC `.sln` producing `.dll` | CMake + Ninja producing a Mach-O `.dylib` (`-dynamiclib`). |
| `__declspec(dllexport)` entry points | `RED4EXT_C_EXPORT` + `RED4EXT_CALL`; optionally `-Wl,-exported_symbols_list,<file>`. |
| Import library / implicit link to the game `.exe` | Unresolved engine symbols may need `-undefined dynamic_lookup`; resolve at runtime through the SDK/loader. |
| MSVC runtime / linker flags | libc++/libSystem; no MSVC runtime. |
| No signing step | **Ad-hoc sign every dylib**: `codesign --force --sign - <dylib>`; verify with `codesign -v`. |
| PDB symbols | `nm -m` / `otool` / `atos`; keep an unstripped copy for symbolization. |

If the plugin has a Windows-only build (MSVC projects, `windows.h` in the entry point), the
build port is the gating work. Do not start by patching the `.dll` and hope the build system
will be reusable.

### Runtime address resolution

Pick the mechanism that matches the recon class:

- **Class (a):** keep `UniversalRelocFunc` / `RawFunc` / `Raw::` and make sure every hash the
  plugin actually compiles in is DB-present and verified. A hash absent from the DB is not
  counted by the gate but resolves to 0.
- **Class (b):** regenerate every embedded table with Epic RVAs at build time, or rewrite the
  table bytes and re-sign. Do not add a runtime patch of the game binary.
- **Class (c):** do not build a plugin. Reproduce the file effect as a tool (Input Loader).
- **Class (d):** keep native/RTTI registration; make sure the registration API exists on
  macOS and that the script/archive paths are UTF-8 and plugin-folder-relative.

### Mod Settings as the worked Windows source

`porting/modsettings/src/red4ext/Main.cpp` (tracked; see `porting/modsettings/README.md`) shows the exact substitutions:

- `DllMain` → `Main` with `EMainReason::Load`; `GetModuleFileNameW(aHandle, ...)` +
  `MAX_PATH` + `wchar_t` → `dladdr`/dyld + `PATH_MAX` + UTF-8 path.
- `Red::TypeInfoRegistrar::RegisterDiscovered()` — native/RTTI registration.
- `aSdk->scripts->Add(aHandle, L"packed.reds" / L"module.reds")` — replace wide literals with
  UTF-8 and keep the scripts in the plugin folder.
- `ArchiveXL::RegisterArchive(aHandle, "ModSettings.archive")` — archive registration, not a
  hard-coded Windows archive path.
- Hooks: 3 live hooks + 3 direct calls by hash, using `REGISTER_HOOK_HASH`,
  `UniversalRelocFunc`, and `ModModuleHookHash` (for example
  `REGISTER_HOOK_HASH(void *, 3993832650, CScriptedDataEnvironment_dtor, ...)`,
  `REGISTER_HOOK_HASH(bool, 3298233196, SkipKey, ...)`,
  `ModModuleHookHash("Manager_ApplyOverrides", 1773342692, ...)`). Commented-out
  `REGISTER_HOOK_HASH` lines in `ApplyOverrides.cpp` are **not** requirements; count only
  live macros.

This source is the template for (d): port the entry point, the path handling, the native
registrar, the script/archive registration, and then verify each live hash through the DB or
its own resolver.

---

## 7. Step 5 — The mandatory loop

The only oracle is runtime. Make the loop cheap, safe, and machine-readable.

### Harness

`scripts/boot_test.sh`:

- Boots the **vanilla script blob** with RED4ext as the only injected dylib.
- Optionally installs a DB, a dylib (currently the Codeware path), and a config for the trial.
- Backs up every touched file, verifies restore by sha256, and restores on `EXIT`.
- Never writes `r6/cache/final.redscripts`; no `-scriptsBlobPath`, no Frida/overlay.
- Runs `tools/classify_boot.py` and writes a boot log + verdict JSON to the repo's local, gitignored artifact directory.

```bash
scripts/verify.sh "$GAME"
scripts/boot_test.sh --tag cw-rows2 --db data/epic25_db.json \
  --dylib build/Codeware.dylib --ignored '[]' --watchdog 70
```

For a plugin other than Codeware, either extend the harness's install path or do the
equivalent backup/install/restore yourself. **Never boot a modified install without a trap
restore.** Snapshot first with `scripts/snapshot.sh`; keep the last working DB/config.

### PASS criteria

`tools/classify_boot.py` defines PASS as **all five**:

| Criterion | Passing value |
|---|---|
| Watchdog exit | `rc == 143` |
| Plugins | `plugin(s) loaded >= 3` |
| Attach failures | `0` ("could not be attached") |
| Crash markers | none (`SIGTRAP`, `SIGBUS`, `SIGSEGV`, `assert`, `terminate`, `Bootstrap std::exception`, `Failed to hook address id`, `LoadGatheredResources`, `[crash] signal`, `exiting now (_exit)`, …) |
| Fatal exception | none in the `.ips` (`exception.type` absent, termination not `CODESIGNING`) |

The `>= 3` threshold is hard-coded for the full TweakXL+ArchiveXL+Codeware/CET set. When
testing a single new plugin, either test it in the full set or read `plugins_loaded` and the
plugin log manually; do not "pass" a one-plugin boot by lowering the bar.

Exit codes: `143` survived/watchdog; `133` SIGTRAP/assert; `134` SIGABRT/terminate.

### Reading a crash

The `.ips` is a **two-line JSON**: a header line and a payload line. `classify_boot.py`
extracts the faulting thread's top frames (`image`, `imageOffset`, `symbol`).

Symbolize **every** frame, immediately:

```bash
DYLIB="build/Codeware.dylib"
nm -m "$DYLIB" | c++filt | grep -i '<name-or-nearby-symbol>'
atos -o "$DYLIB" -arch arm64 0x<IMAGE_OFFSET>
otool -tvV "$DYLIB" | grep -n -A20 -B10 '<offset>'
```

For game frames, build the binary index (`python3 tools/image_index.py build`) and use
`python3 tools/image_index.py funcstart 1:0x<OFF>` to find the containing function. For
loader/dylib frames, `nm -m | c++filt` is usually enough because the plugins are unstripped.

Typical frame-to-cause wins from the record: `memmove(dest=0x8)` → `g_pools` mismatch →
allocation null; `lua_checkstack(NULL)` → `ScriptBinderLoad` skipped; `blr x8` with
`x12=0x39532858` → baked `OpcodeHandlers` BSS row; `ldr x9,[x8+0x88]` → `Handle_ctor` wrong.

### Discipline

- One hypothesis per boot. Change one table/site at a time.
- Record **symptom → symbolized cause → fix** in a table; this becomes the map for the next port.
- **Do not launch for address discovery.** Use `tools/oracle_resolver.js`,
  `tools/oracle_rtti_walk.js`, `tools/codeware_spec.py`, `tools/re_docs.py`, and static
  derivation; reserve boots for behavior.
- Keep the working install restorable at all times. `scripts/boot_test.sh` restores by
  hash; `scripts/snapshot.sh` / `scripts/restore.sh` are the manual safety net.
- A boot that "loads then dies" is a table bug, not a gate bug. Go back to Step 0/2.

---

## 8. Step 6 — Non-code assets

### redscript

- Keep `.reds` sources in the plugin folder or a dedicated scripts folder.
- Compile into the **modded** cache; never overwrite the vanilla blob:

```bash
cd "$GAME"
# remove duplicate staging if present (the recorded run had r6/scripts/zz_epic_tweakxl)
rm -rf r6/scripts/zz_epic_tweakxl
engine/tools/scc -compile r6/scripts -outputCacheFile r6/cache/modded/final.redscripts
```

- `scc` may exit non-zero on the "outdated mods" warning; look for
  `Output successfully saved`. The output is ~18.9 MB.
- Launch with `-scriptsBlobPath=r6/cache/modded/final.redscripts` (see
  `config/launch_epic_modded.sh`); leave `r6/cache/final.redscripts` untouched.
- Recompile after changing a framework's scripts. A 1.20.3 script cache under a 1.21.2
  Codeware produced a `vtable+0xC8 = 0` crash; the fix was 1.21.2 scripts + `scc`.
- A modded script cache compiled with Codeware deliberately ignored still reaches script init
  and SIGTRAPs there — expected, and distinct from a cache problem.

### Archives (RDAR)

- Archives are RDAR containers. The path is not the mechanism; **registration** is.
- Preferred macOS pattern in this record: ship the archive in the plugin folder and register
  it from the plugin, e.g. `ArchiveXL::RegisterArchive(aHandle, "ModSettings.archive")`.
- Windows managers often stage under `archive/pc/mod`; do not assume that path on macOS. If an
  upstream port references `archive/mac`, verify it against the actual build before relying
  on it. The recorded working installs use plugin-folder registration and ArchiveXL.
- Keep `.archive` and `.xl` extensions distinct and register the exact file name you ship.
- Legacy copies outside the plugin folder are a migration concern only; delete them only
  when the new copies are present and the file is not locked.

### Input XML (the plugin-less port pattern)

Input Loader is a **file producer**, not a runtime hook. The engine already owns
`Player/Input`, `InputContextFile`, `InputMappingFile`, `inputUserMappings`, and
`inputContexts`.

```bash
python3 tools/input_loader_mac.py --game "$GAME" --install
# drop mod bindings in <game>/r6/input/*.xml, then re-run --install
python3 tools/input_loader_mac.py --uninstall
```

Rules mirrored from upstream:

- Base files stay vanilla: `r6/config/inputContexts.xml`, `r6/config/inputUserMappings.xml`.
- Mod fragments live in `r6/input/*.xml` (recursive).
- Route `mapping/buttonGroup/pairedAxes/preset` → `inputUserMappings.xml`;
  `blend/context/hold/multitap/repeat/toggle/acceptedEvents` → `inputContexts.xml`.
- Honour `append="true"`; otherwise replace the node with the same `(tag, name)` or append.
- No mod fragments → vanilla files are copied byte-for-byte into `r6/cache/`.
- Write `engine/config/platform/mac/input_loader.ini` (macOS platform dir, not `pc/`).
- The only DLL-only feature is the dynamic `InputLoader::Add` C++ API for other plugin
  dylibs; static `r6/input/*.xml` mods work without it.

### Localization

- Keep localization JSON/onscreens inside the registered archive (see Mod Settings'
  `src/wolvenkit/source/archive/base/localization/en-us/onscreens/`).
- Use UTF-8; do not overwrite vanilla localization files.
- Validate that the archive is registered before chasing missing strings.

---

## 9. Step 7 — Signing, install layout, and verification

### Signing

- After **any** byte patch or rebuild: `codesign --force --sign - <dylib>`; then
  `codesign -v <dylib>`.
- A patched `__TEXT` page in an ad-hoc-signed dylib invalidates the CodeDirectory; the kernel
  kills the process when the page faults (`EXC_BAD_ACCESS / SIGKILL`, termination
  `CODESIGNING / Invalid Page`). This looks like a logic bug until you read the `.ips`.
- If preserving the input signature size matters (binary patch in place of a signed artifact),
  reuse the identifier: `codesign --force --sign - -i <identifier> <out>`.
- The game binary's five entitlements are reported by `scripts/install_epic.sh`:
  `allow-dyld-environment-variables`, `disable-library-validation`,
  `allow-unsigned-executable-memory`, `allow-jit`, `disable-executable-page-protection`.
  Re-signing the game is **opt-in** (`RESIGN=1`); the default is a read-only report. Do not
  re-sign the game as part of a routine plugin install.

### Install layout

```text
<game>/
  red4ext/
    RED4ext.dylib
    bin/x64/cyberpunk2077_addresses.json      # DB, UUID-gated
    bin/red4ext_plugin_check
    config.ini                                # ignored = [], core_hooks = [...]
    plugins/
      <name>/
        <name>.dylib
        packed.reds / module.reds / *.archive / *.xl / fonts / user.ini
  r6/
    cache/
      final.redscripts                        # VANILLA — never overwrite
      modded/final.redscripts                 # modded blob
      inputContexts.xml                       # Input Loader output
      inputUserMappings.xml
    input/*.xml                               # mod input fragments
  engine/config/platform/mac/input_loader.ini
  launch_epic_test.sh / launch_epic_modded.sh
```

Recorded plugin folder names: `TweakXL`, `ArchiveXL`, `Codeware`,
`cyber_engine_tweaks`, `mod_settings` (Mod Settings). Use one folder per plugin; do not
scatter a plugin's dylib and assets across the game tree.

### Verification

```bash
scripts/verify.sh "$GAME"                     # UUID, DB stats, per-plugin gate, config, log
scripts/snapshot.sh                           # before changes
scripts/restore.sh "$GAME"                    # restore working DB/config (backs up)
scripts/boot_test.sh --tag <name> ...         # one controlled boot + verdict
```

Checklist:

- [ ] `dwarfdump --uuid` matches `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`;
      `CFBundleVersion` is `5814786`.
- [ ] DB uuid/version match; `entries`/`verified` are the intended build; the live file is
      the file you just rebuilt (**not** a stale copy).
- [ ] `red4ext_plugin_check <db> <dylib>` is `OK`; remember `OK` is not offset proof.
- [ ] `codesign -v` passes on every installed dylib.
- [ ] `boot_test.sh` verdict is PASS; plugin count is the expected set; attach failures 0.
- [ ] Plugin log shows the expected init/hook/service/asset lines; not just "loaded".
- [ ] No stale Steam RVA in the final dylib (`tools/audit_steam_rva.py`, adapted per plugin).
- [ ] The vanilla script cache is untouched; the modded cache is the one you compiled.
- [ ] Snapshot the working state; confirm you can restore it.

- Epic's **Verify integrity** in the launcher restores the game binary and its signature — the
  escape hatch when a binary-level experiment goes wrong.
- The game runs unmodded with no loader and no DB installed (validated): removing `red4ext/`
  entirely is a safe rollback state.

---

## 10. Pitfalls catalogue (from the real crashes)

| Symptom | Root cause | Fix / rule |
|---|---|---|
| `SIGKILL (Code Signature Invalid)`, termination `CODESIGNING / Invalid Page`, fault in `MacRows() → memcpy` | Patched a signed `__TEXT` page; CodeDirectory invalid | Ad-hoc re-sign after every patch; verify with `codesign -v`. |
| `patch=far error=-2/-3`, then SIGBUS | Hook target is mid-function or a 4-byte stub | Snap to an **exact `LC_FUNCTION_STARTS`** entry with size `>= 16`, or a documented branch thunk. |
| SIGBUS in `CRTTISystem_Get` / SDK init | SDK `macOSAddressTable` still Steam | Rewrite the whole table; `CRTTISystem_Get = 1:0x19EA214`, not the containing `0x10B3B18`/`0x10B3CAC`. |
| `Memory_PoolStorage_OOM`, `memmove(dest=0x8)` | `MacSupport.cpp` `g_pools` (20 PoolStorageProxy RVAs) Steam → dlsym mismatch → null allocation | Replace all 20 with Epic RVAs; cross-check against `nm` exports. |
| SIGSEGV in RTTI init, `ldr x9,[x8+0x88]` | `Handle_ctor` hash 3121353053 mapped to `0x19CDE68`, not a ctor | Real ctor `1:0x195E724`; audit every Steam literal. |
| Modded cache SIGSEGV, `vtable+0xC8 = 0` | `ISerializable_sub_C0` TrapStub + a 1.20.3 script cache under 1.21.2 Codeware | Map to `1:0x19e70ac`; install 1.21.2 scripts; recompile with `scc`. |
| CET `lua_checkstack(NULL)` | `MacAddresses.hpp` `ScriptBinderLoad` still Steam `0x1113E44`; Epic skipped it, so `LuaVM::Initialize` never ran | `0x1A484E4` with a prologue/deferral guard. |
| `[cet] [vault] MISMATCH`; hash 3578730042 trap stub | CET `MacVault.cpp` `g_pools` (35 Steam rows); OOM row wrong | Replace all 35; OOM → `1:0x240DC` (real function, not a stub). |
| `blr` null in script VM; `x12=0x39532858` | CET baked `OpcodeHandlers = 0x9A5C940` (BSS, zero) | Epic `0x9A66A10`; also fix `CStack_vtbl`, `ResourceDepot`, `CGameEngine` data rows. |
| Hash resolves to the wrong function in one build | SDK row shadowing: pristine Steam rows appear **before** the injected anchor and win by first-match | Rewrite every pre-anchor row, not just the injected block; re-apply the overlay after every configure. Example: `CScript_RunPureScript` 3791200470 was Steam `0x1098FC0`. |
| Duplicate pre-marker rows | Same first-match problem; later duplicate does not override | Dedupe/rewrite the earlier row; verify the generated header, not the source intent. |
| Rebuilt DB has no effect | Forgot to copy it to the live game | `install`/`restore.sh` then `verify.sh`; check live stats and UUID; this cost two extra boots in the record. |
| A Windows `.dll` "loads" or fails oddly | PE32+ x86-64 input on arm64 macOS | `file` first; a PE cannot load. Port the mechanism (Input Loader) or rebuild as Mach-O arm64. |
| A hook "works" but a feature is silently missing | Trap-stub temptation: point an unresolved hook at a never-called twin so the plugin survives | Refuse the stub; derive the real address. It would have silently disabled 8 real Codeware hooks. |
| An offset is an exact function start but still crashes | "Exact start" ≠ "correct function" (containing/near-miss) | Prove identity by prologue, callers, vtable slot, RTTI name, or a verified anchor. |
| A "verified" anchor caused a crash | Verified-but-wrong is worse than unverified | Revert to the honest count; verify by behavior, not by wishful static matching. |
| Gate passes but the plugin still crashes | Self-resolving plugin (class b) | Patch its own tables; the DB gate was cosmetic. |
| Game refuses after a plugin change | DB UUID/version mismatch or DB-present unverified hashes | Match `C2BDBD51…` / `2.5.0`; resolve or remove the unverified entries; do not fake `verified`. |
| SIGSEGV at `Cyberpunk2077+0x49d03bc` on save load after `.xl` discovery is fixed | node deletion swapped a dummy `worldStaticMeshNode` into a cooked mesh node's setup (`Weeee #1390` `test_glass_megabuilding`, innerNodeIndex 495); the cooked instance read the dummy's `meshAppearance` CName as a pointer. Not `RegisterSpots`, not streaming blocks | never swap nodes for cooked/instanced types; `HideNodeSetup` (scale 0, Z −2000), `HideCookedMeshInnerNode`, `HideInstancedMeshInnerNode`; streaming-block merging stays ON by default |
| Wardrobe freeze on inner-torso families (`Equipment-EX`) | same-thread self-deadlock: the game holds the owner's `gameAttachmentSlots` byte lock (+0x100) and calls GetSuffixes; ArchiveXL's inner-sleeves check waits on it forever | `SlotsReadGuard` try-acquires a reader; if write-locked, skip the check and keep the game's suffix (`[axl] visual-tag check skipped`) |

---

## 11. Checklist template + definition of done

Copy this into the task/PR and tick as you go.

### Port checklist

**Preflight**

- [ ] Snapshot the working game-side state (`scripts/snapshot.sh`).
- [ ] `scripts/verify.sh "$GAME"` is green; note DB uuid/version/verified count.
- [ ] Confirm game UUID/version; confirm the loader/`red4ext_plugin_check` work.
- [ ] Identify the plugin's Windows input (`.dll`, source, build system, assets).

**Recon (Step 0)**

- [ ] Classify (a)/(b)/(c)/(d) with evidence.
- [ ] List every address table/resolver and every runtime asset.
- [ ] Read `red4ext_plugin_check` first line; read `UsesLoaderAddresses`.
- [ ] Write the one-sentence premise to prove or disprove.

**Premise (Step 1)**

- [ ] Prove whether the plugin reads the DB (`strings`/`nm`/source).
- [ ] Record the gate rule: DB-present-unverified only.
- [ ] Separate "satisfy the gate" from "replace embedded Steam RVAs".

**Path (Step 2)**

- [ ] Choose binary patch, source rebuild, or hybrid, with a reason.
- [ ] For a rebuild: confirm branch, SDK, deps, CMake/Ninja, deployment target.
- [ ] For a patch: identify table/site offsets and the re-sign plan.

**Addresses (Step 3)**

- [ ] Enumerate all three address spaces for this plugin.
- [ ] Derive candidates with the tools; record the evidence for each.
- [ ] Every code target is an exact `LC_FUNCTION_STARTS` entry (`funcstart`), size `>= 16`
      or a documented thunk.
- [ ] Identity check: prologue/callers/vtable/RTTI/export.
- [ ] No Steam RVA remains; no containing/mid-function target; no trap stub.
- [ ] Mark verified only after the behavior boot.

**Code port (Step 4)**

- [ ] Replace `DllMain` with `Main`/`Query`/`Supports`.
- [ ] Replace Win32 paths/strings/handles with dladdr/dyld/UTF-8/filesystem.
- [ ] Replace `__declspec`/`WINAPI` with `RED4EXT_C_EXPORT`/`RED4EXT_CALL`.
- [ ] Translate the build to CMake/Ninja; build an arm64 `.dylib`.
- [ ] Ad-hoc sign; `codesign -v`.

**Assets (Step 6)**

- [ ] redscript compiles into `r6/cache/modded/final.redscripts`; vanilla cache untouched.
- [ ] Archives are in the plugin folder and registered (ArchiveXL).
- [ ] Input XML merged with `tools/input_loader_mac.py`; mac ini written.
- [ ] Localization inside the registered archive; UTF-8; no vanilla overwrite.

**Loop (Step 5)**

- [ ] Keep the trap restore; one hypothesis per boot.
- [ ] Read the two-line `.ips`; symbolize every frame.
- [ ] Record symptom → cause → fix for every boot.
- [ ] No address-discovery boots; use the oracles/static tools instead.

**Install and verify (Step 7)**

- [ ] Per-plugin folder `red4ext/plugins/<name>/`; dylib + assets together.
- [ ] DB/config live files match the repo; `verify.sh` green.
- [ ] `red4ext_plugin_check` `OK`; `codesign -v`; boot verdict PASS.
- [ ] Feature log lines show the plugin's actual work.
- [ ] Snapshot after success; verify rollback.

### Definition of done

A port is done only when **all** of these are true:

1. The runtime mechanism is documented and matches the implementation (class a/b/c/d, with
   every table enumerated).
2. Every embedded table and code site that pointed at Steam has an Epic equivalent, and
   `tools/audit_steam_rva.py` (or an equivalent scan) finds no remaining Steam RVA in the
   shipped artifact.
3. The artifact is Mach-O arm64, ad-hoc signed, and `codesign -v` passes.
4. The plugin loads in the full expected set; `attach failures == 0`; no crash markers; no
   fatal `.ips` exception.
5. The plugin's behavior is visible in its log or output (hooks attached, natives registered,
   scripts loaded, archive registered, input merged), not just "loaded".
6. `red4ext_plugin_check` says `OK` for the installed DB; the DB UUID/version match the game.
7. The vanilla script cache is untouched; the modded cache was compiled from the matching
   sources.
8. A snapshot exists, and the rollback path is known to work.
9. The project record (`docs/JOURNEY.md`, `docs/LESSONS.md`, this playbook) reflects any new
   failure mode or tool.

---

## 12. Honest cost model

Measured in `docs/JOURNEY.md` § 10 for the Codeware+CET campaign. Use it for planning, not as a
verdict.

| Dimension | Measured / recorded |
|---|---|
| Wall-clock of the campaign | **≈14.5 h** of boot-and-analyse time (snapshot timestamps). |
| Game boots | **~25–30 launches**, each resident in the watchdog window; ~23 logged boot runs plus oracle/inline runs. |
| Cost per boot | **60–100 s** game runtime, plus log/`.ips` analysis and reasoning. |
| Hard crashes captured | **19 `.ips`** in one capture day; ~20–25 total including loader `_exit` crashes without `.ips`. |
| Distinct crash→cause→fix cycles | **14** (Appendix A of JOURNEY). |
| Binary index build | **~2 s** one process over the 164 MB image. |
| Index query latency | **0.49 s** measured (`funcstart`); was ~12 s before the index. |
| `scc` script-cache compile | seconds–tens of seconds; ~18.9 MB blob. |
| `cmake --build -j10` | minutes (66–81 targets, static LuaJIT/imgui). |
| Peak RAM per tool process | **~1 GB estimate** (164 MB image + ~164 MB `uint32` array + SQLite). |
| RAM across `-j10` builds | a few GB estimate. |
| Disk | repo 1.8 GB incl. local build trees/artifacts; game binary 164 MB; produced dylibs 5.2 MB + 10.9 MB; snapshots ~65 MB. |
| Network fetched once | ~229 MB. |

### What dominates wall-clock

1. **Serial boots, not compute.** You cannot run two instances against the same install. Each
   hypothesis costs a 60–100 s boot plus analysis. The CPU cores idle most of the time.
2. **Hypothesis count.** A Steam RVA only reveals itself at runtime. 14 distinct failures
   meant 14 separate boots; more cores do not shorten a boot.
3. **Breadth of tables.** Three address spaces per plugin, each with its own mechanism,
   means many separate Steam→Epic rewrites and many validation boots.
4. **Build-system yak-shaving.** CET needed the right branch, a version tag, vendored deps,
   Homebrew static libs, an overlay patcher, and an exported-symbols list. That is real time
   with no plugin behavior until the end.

### Budget rules

- **Static work is cheap; boots are expensive.** Batch derivations, build indexes, and use
  the resolver/RTTI oracles before launching.
- **Never launch for address discovery.** Launch to validate behavior, not to find offsets.
- **One change per boot.** A boot that changes three things tells you nothing when it fails.
- **Prefilter Steam RVAs statically.** Enumerate all tables and constants; do not discover
  them one crash at a time.
- **Keep the loop machine-readable.** `boot_test.sh` + `classify_boot.py` turned ~25 risky
  experiments into safe, comparable PASS/FAIL runs; that is the highest-leverage tooling.
- **A bigger machine will not help.** The bottleneck is the sequential feedback loop and the
  reasoning per hypothesis, not FLOPs.

---

## Appendix — Worked examples at a glance

| Plugin / framework | Steps exercised | Recon class | Path taken | Address work (highlights) | Boot evidence | Result |
|---|---|---|---|---|---|---|
| **Codeware 1.21.2** | 0b, 1, 2 (both), 3, 4, 5, 6, 7 | (b) own tables | Binary patch first, then **source rebuild** (`mac-v1-1.21`) | MacRows 139 rows (`0x3f7818`, 16-byte stride); SDK `macOSAddressTable`; 20 `MacSupport.cpp` `g_pools`; `Handle_ctor` `1:0x195E724`; `OpcodeHandlers` `0x9A5C940 → 0x9A66A10`; `CStack_vtbl`; `ResourceDepot`; `Memory_Vault` OOM | Codeware cycles (JOURNEY rows 1–8); final **3 plugins**, vanilla blob PASS, then modded PASS | `Codeware.dylib`; loads + services + scripts |
| **CET 1.38.0** (final stack: 1.38.1) | 0a+0b, 1, 2, 3, 4, 5, 7 | (a) + (b) | **Source rebuild** (`macos-upstream`) | `ScriptBinderLoad` `0x1113E44 → 0x1A484E4` (+ deferral); `MacVault` 35 rows; `OpcodeHandlers` `0x9A5C940 → 0x9A66A10`; 4 stale non-`__TEXT` rows; 14 DB hashes | CET cycles (JOURNEY rows 9–14); final **4 plugins**, 0 attach failures | `cyber_engine_tweaks.dylib`; Lua VM + 15 hooks + overlay |
| **Input Loader** | 0c, 1, 2, 6, 7 | (c) file producer | **Reimplement as a tool**, no plugin | None; engine already owns the input config keys | boot verdict (input loader trial) | `tools/input_loader_mac.py`; merges XML + writes mac ini |
| **Mod Settings** | 0d+0a, 2, 3/4, 6, 7 | (d) + hash hooks | **Windows→macOS source port**, tracked in `porting/modsettings/` (see its README) | 3 live hooks + 3 direct calls by hash (`REGISTER_HOOK_HASH`, `UniversalRelocFunc`, `ModModuleHookHash`); the SDK table carries the plugin's own hashes | Step 5 loop per fix; final stack has it as the 5th framework plugin | Template for `DllMain`→`Main`, `GetModuleFileNameW`→dyld, `wchar_t`→UTF-8, RTTI registrar, `scripts->Add`, `ArchiveXL::RegisterArchive` |
| **ArchiveXL 1.27.4** (macOS port) | 0, 1, 2 (diff-based port), 3, 4, 5, 7 | macOS 2.5 port, tracked diff `archivexl-epic25-mac.diff` | `porting/archivexl/` (base fentz26 `033f7ec`) | 2.5 archive scope 6; `worldStreamingSector`/`worldCompiledSector` RTTI layout; `StreamingSector_PostLoad` hook `1:0x4aaa3d0` (DB correction 3972601611); streaming blocks ON by default; `HideNodeSetup`/`HideCookedMeshInnerNode`/`HideInstancedMeshInnerNode`; `SlotsReadGuard`; log flush | 8 plugins, 0 attach failures; Weeee wall/glass hidden and wardrobe freeze fixed (confirmed in game) | `ArchiveXL.dylib`; `QuestPhase`/`RegisterSpots` still off |

Use the table to pick the closest precedent, then follow the numbered steps. When in doubt,
re-read Step 1: **prove the premise before optimizing it.**
