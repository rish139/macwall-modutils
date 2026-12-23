# ArchiveXL 1.27.4 for Epic 2.5 on macOS: local changes

`archivexl-epic25-mac.diff` is the complete set of local changes layered on the macOS port it was
built from: `upstream/archivexl-fentz26` (commit `033f7ec`, branch `main`). The diff is the tracked
copy of the changes; the patched working tree is local and gitignored.

What it contains:

- **macOS 2.5 archive scope (`src/App/Archives/ArchiveService.hpp`, `ArchiveService.cpp`, `ExtensionLoader.cpp`).**
  The vendored fentz26 SDK's `RED::ArchiveScope::Mod` is 4 (2.3.1), while the 2.5 engine's mod group has scope 6
  (`[Depot] group scope=6 basePath=".../archive/mac/mod/"` with `ARCHIVEXL_DEPOT_TRACE=1`). Discovery filters
  `group.scope == Mod`, so the 2.5 rebuild loaded no `.xl` files at all: the log still said `All archive extensions
  loaded.` but had zero `Loading "*.xl"` lines and `No translations/journal entries/factories to merge`.
  `ModArchiveScope = static_cast<Red::ArchiveScope>(6)` now drives discovery and group stamping/filtering.
  Proof (2026-12-19 boot `framework_audit_final`): 31 `Loading "*.xl"` lines including `Weeee.archive.xl`, en-us
  translations/voiceover maps merged, 2 factories loaded, 8 plugins/0 attach failures, and
  `StreamingSector_PostLoad` at `image_offset 0x4aaa3d0` installed with 11 hits. Streaming-block merging is ON by
  default (below), and Weeee's wall and glass are hidden — confirmed in game.
- **Streaming-block merging ON by default (`src/App/Extensions/WorldStreaming/Extension.cpp`).**
  `PostConfigure` registers every `.xl` `streaming.blocks` entry as a ResourcePatch on
  `base\worlds\03_night_city\_compiled\default\03_night_city.streamingworld`; the block-merge write
  matches the 2.5 RTTI layout. Restores the world content of 14 block mods (Weeee slide, Dark Future
  worldbuilder, Deceptious mods…). `ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out.
- **Save-load crash root cause (proven): the dummy-node swap.** The port's node deletion swapped a
  dummy `worldStaticMeshNode` into the setup of a cooked mesh node (Weeee #1390
  `test_glass_megabuilding`, innerNodeIndex 495); the cooked-mesh instance read the dummy's
  `meshAppearance` CName ("default", FNV1a64 `0xebada5168620c5fe`) as a pointer → SIGSEGV at
  `Cyberpunk2077+0x49d03bc`. **Not `AIWorkspotManager::RegisterSpots`** (the crash recurred with it
  off), and **streaming blocks were never the cause**. Fix: never swap nodes for cooked/instanced
  types; `HideNodeSetup` (setup scale 0, Z −2000), `HideCookedMeshInnerNode` (clears the inner
  record's mesh path; the engine skips attaching), `HideInstancedMeshInnerNode` (zeroes the
  per-instance RenderProxyTransform scales via `transformRanges`). Weeee's wall and glass are
  hidden; confirmed in game.
- **macOS log writer flushes INFO/DEBUG lines.** Crashes used to erase the INFO lines, so "no patch
  line in the log" after a crash proved nothing.
- **Equipment-EX wardrobe freeze (proven): same-thread self-deadlock.** The game write-locks the
  owner's `gameAttachmentSlots` byte lock (`+0x100`) and, while holding it, calls `GetSuffixes`;
  ArchiveXL's inner-sleeves check (`IsVisualTagActive` → `FindSlotData`) waits on that lock forever.
  Only inner-torso families with the inner-sleeves suffix froze. Fix: `SlotsReadGuard` try-acquires
  a reader without waiting; if write-locked, skip the check and keep the game's suffix (log line
  `[axl] visual-tag check skipped`). Confirmed in game.
- **Still fail-closed OFF (unverified 2.5 layouts; QuestPhase has installed consumers, see below):** QuestPhase
  (`ARCHIVEXL_MAC_QUESTPHASE=1`) and `AIWorkspotManager::RegisterSpots`
  (`ARCHIVEXL_MAC_SPOTS_HOOK=1`). Bisect gates: `ARCHIVEXL_MAC_NO_EXTENSIONS=Name[,Name…]`
  (comma-separated extension names: `ResourceMeta`, `ResourceLink`, `ResourcePatch`, `Mesh`,
  `FactoryIndex`, `Localization`, `Journal`, `Animation`, `Transmog`, `Attachment`, `Customization`,
  `Garment`, `PuppetState`, `QuestPhase`, `WorldStreaming`, `InkSpawner`; listed extensions are not
  registered that boot, mirroring Codeware's `CODEWARE_MAC_NOHOOKS`) and
  `ARCHIVEXL_MAC_NO_SECTOR_HOOK` (skips the PostLoad detour as a bisect aid; the PostLoad hook is
  proven innocent and stays on — the Weeee sector patch rides it).
- **QuestPhase fail-closed off on macOS 2.5 (`src/App/Extensions/ExtensionService.cpp`).** The first
  real save load after the scope fix (2026-12-19, 16:45 session) merged 32 configured phases from
  `darkfuture.archive.xl`/`they_will_remember.xl` into `base\quest\cyberpunk2077.quest`, then the
  engine exited fatally mid-load: no macOS crash report (engine self-termination, no `ReportCrash`),
  quest restore never reached (`QuestsSystem_OnGameRestored`/`QuestRootInstance_Start` 0 hits in the
  final stats write, death ~5 s after the merge lines). `PatchPhase` pushes a hand-built
  `questPhaseNodeDefinition` plus socket connections into the live quest graph with the vendored
  pre-2.5 SDK layouts (`questGraphDefinition`/`questNodeDefinition`/`questSocketDefinition`),
  unverified on 2.5 — the same layout-drift family as `worldStreamingSector`. The quest graph
  layouts remain unverified on 2.5, so the extension stays off on Apple unless
  `ARCHIVEXL_MAC_QUESTPHASE=1` is set (verification work only, after RTTI-validating the quest
  layouts like WorldStreaming's `IsSectorLayoutValid`). Mods keep the phase-less behaviour they
  always had on this build: Dark Future and They Will Remember were `installed`/working without
  their phases, since no `.xl` loaded before the scope fix. Cost (checked 2026-12-22 against the installed `.xl` files): the
  12 Dark Future quest phases (vehicle sleep, general voicelines, withdrawal/blackout/crash animations, impaired driving, therapy,
  humanity-loss restore, biocorruption tutorial, dealer quest, relax action, item-consume animation) and the 18 They Will
  Remember redemption quest phases (36 entries: base game and Phantom Liberty parents) are not merged; the rest of both mods works. What that costs in play is not confirmed.
  Dark Future's New Game+ support is a separate `resource` patch and is applied. Verified statically 2026-12-22 by dissecting the
  resources: no hard link reaches any of these phases (their only reference is the `.xl` `quest:` list; DF's parent
  `df_combined_scope.quest` is a virtual scope that maps onto the base quest), and the scripts that wait for the scenes to finish
  (energy-0 blackout, crash, withdrawal, vehicle sleep, consume animation) should never get their completion fact reset, so those
  follow-ups, such as the blackout's time skip, are not expected either. This is read from the files; nobody has confirmed it in play.
- **Epic 2.5 world-streaming layout (`src/Red/StreamingSector.hpp`, `src/App/Extensions/WorldStreaming/Extension.cpp`).**
  The vendored RED4ext.SDK headers predate the 2.5 compiled-sector split (their RTTI is `A6656ADC`,
  `worldStreamingSector` size 0xE0; 2.5 is `C2BDBD51`, size 0xE8, `compiled` is the 0x68-byte
  `worldCompiledSector` at +0x40, `localInplaceResource` at 0xA8, `externInplaceResource` at 0xC8,
  `level` at 0xE0, node setups are 0x90-byte `worldCompiledNodeInstanceSetupInfo` records, and
  `nodeIndex` lives in the versioned tail: bits 0..18 at +0x70 for buffer version >=68, bits
  0..19 at +0x78 for version 62..67). `PatchSector` now validates the 2.5 RTTI layout before
  touching a sector, resolves node setups and node definitions through `CompiledSector` (nodes at
  +0x70, checked bounds), and logs/fails closed on a mismatch instead of reading stale offsets.
  Cooked/instanced nodes are hidden without swapping the node: `HideNodeSetup` (setup scale 0,
  Z −2000), `HideCookedMeshInnerNode` (clears the inner record's mesh path), and
  `HideInstancedMeshInnerNode` (zeroes per-instance RenderProxyTransform scales via
  `transformRanges`). `worldInstancedMeshNode` element mutations/deletions and
  `worldCollisionNode` edits are refused with an error on 2.5 until their layouts are ported.
- **Customization appearance-range guard (`src/App/Extensions/Customization/Extension.cpp`).**
  Rejects a null endpoint or inverted `Red::Range<AppearanceDescriptor>` (and a null request)
  before iterating, because `Red::Range::operator bool()` only compares `begin != end`; this was
  the new-game customization SIGSEGV at `0x0` (`docs/LESSONS.md` §3.3).

- **Skinned component layout: male V was bald on the older hairstyles (proven, fixed 2026-12-22).** The 2.5 branch of the
  vendored SDK describes `entSkinnedMeshComponent` with the right offsets in its comments, but its parent
  `entISkinTargetComponent` still had the 2.3.1 fields, 8 bytes short. On macOS the compiler starts a derived class in
  its parent's tail padding, so every member landed 8 bytes low, and the SDK's layout asserts that would have said so
  are off on macOS. `FixCustomizationComponents` (called from the ResourcePatch builder hook even when no patch
  applies) then wrote the hair colour name over the mesh path: the hair had no mesh and nothing was logged. Proof: the
  value it overwrote was the FNV1a64 of the hair's own `.mesh` path for all seven styles in the diagnostic run, and the
  styles without an override table for V's colour (17 and 27) kept their hair. Fix:
  `sdk-macos-2.5-skinned-layout.diff` corrects the parent and the four derived types it affects (garment, cloth,
  physical and customization components had the same fault); `static_assert`s in `Garment/Wrapper.cpp` now fail the
  build if the offsets move; `FixCustomizationComponents` no longer reads `partsOverrides[0]` of an empty array.
  Confirmed in game on every male style. Framework bundle v0.2.0 still has the fault; v0.2.1 ships the fix. `tools/layout_audit.py` checks every SDK type against the game's RTTI.

The `StreamingSector_PostLoad` hook hash is resolved at runtime from the installed
`cyberpunk2077_addresses.json` through the SDK DB resolver
(`lib/Support/macOS/ArchiveXLAddressResolver.cpp`). The corrected Epic 2.5 row is
`3972601611 -> 1:0x4aaa3d0` (previously `1:0x4aaae38`, which hooked an unrelated resource
PostLoad helper); it lives in `data/db_corrections.json` and must be installed in the game DB
before running this dylib (`python3 tools/db_fix.py --apply --install --regen-docs`). The
ArchiveXL dylib itself embeds no address table.

Rebuild (on a fresh copy of the upstream tree at `033f7ec`, submodules initialized; use the Game 2.5 SDK
`upstream/sdk-macos-fentz26` and **must** define `RED4EXT_GAME_VERSION_25`). The vendored SDK is the old
2.3.1 layout; its `Callback<void (*)()>` uses a 32-byte inline buffer instead of 2.5's 64-byte one, so a
build without the define corrupts registers in `CRTTISystem::AddRegisterCallback` and crashes at plugin load
(`EXC_BAD_ACCESS` in `Core::Application::Bootstrap` after `Support::RedLibProvider::OnBootstrap`). The same
define selects the 2.5 RTTISystem, GameEngine, Stack and Callback layouts. CMake fetches the pinned spdlog
1.16.0 and yaml-cpp 0.8.0 tarballs on first configure; for an offline build pass local source dirs with
`-DFETCHCONTENT_SOURCE_DIR_SPDLOG=<spdlog-src>` and
`-DFETCHCONTENT_SOURCE_DIR_YAML-CPP=<yaml-cpp-src>`.

```sh
SRC=<archivexl-src>       # fresh copy of upstream/archivexl-fentz26 at 033f7ec, submodules init
BUILD=<archivexl-build>
(cd "$SRC" && patch -p1 < <repo>/porting/archivexl/archivexl-epic25-mac.diff)   # fresh copy only
(cd upstream/sdk-macos-fentz26 && patch -p1 < <repo>/porting/archivexl/sdk-macos-2.5-skinned-layout.diff)   # fresh checkout of 64c1cd0 only
python3 tools/layout_audit.py --sdk upstream/sdk-macos-fentz26 --source "$SRC/src"   # must exit 0
cmake -S "$SRC" -B "$BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DRED4EXT_SDK_DIR="$PWD/upstream/sdk-macos-fentz26" \
  -DCMAKE_CXX_FLAGS="-DRED4EXT_GAME_VERSION_25"
cmake --build "$BUILD" -j 10
codesign --force --sign - "$BUILD/ArchiveXL.dylib"
codesign --verify --verbose=2 "$BUILD/ArchiveXL.dylib"
# targeted snapshot of the game-side files, then copy over
bash scripts/snapshot.sh --path red4ext/plugins/ArchiveXL --path red4ext/bin/x64/cyberpunk2077_addresses.json
cp "$BUILD/ArchiveXL.dylib" "/Users/Shared/Epic Games/Cyberpunk2077/red4ext/plugins/ArchiveXL/ArchiveXL.dylib"
cmp "$BUILD/ArchiveXL.dylib" "/Users/Shared/Epic Games/Cyberpunk2077/red4ext/plugins/ArchiveXL/ArchiveXL.dylib"
```

`src/App/Project.hpp` is generated by CMake and ignored; it is not part of the diff. Refresh the
diff after any change to the working tree:

```sh
git -C upstream/archivexl-fentz26 diff HEAD > porting/archivexl/archivexl-epic25-mac.diff
git -C upstream/sdk-macos-fentz26 diff HEAD > porting/archivexl/sdk-macos-2.5-skinned-layout.diff
```
