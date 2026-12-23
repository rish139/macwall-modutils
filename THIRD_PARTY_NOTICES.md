# Third-party notices

This repository contains original tooling, generated address data, and documentation.
It contains **no game files** and no third-party mod files. The following upstream projects
are referenced, cloned at build time, or their generated address data is included under
`data/base/`; upstream licenses are noted where relevant.

## Upstream projects used

| Project | Author(s) | Use here |
|---|---|---|
| [RED4ext](https://github.com/WopsS/RED4ext) / [RED4ext.SDK](https://github.com/WopsS/RED4ext.SDK) | WopsS (Octavian Dima), contributors | Loader/SDK lineage; hash/name semantics |
| [RED4ext-macos](https://github.com/jackmaxwil/RED4ext-macos) / [RED4ext.SDK-macos](https://github.com/jackmaxwil/RED4ext.SDK-macos) | jackmaxwil | macOS port lineage; Steam 2.5 address DB in `data/base/jackmaxwil_steam_2.5.0.json`; port/RE docs |
| [fentz26 2.5 SDK/forks](https://github.com/fentz26/RED4ext.SDK-macos/tree/game-2.5) | fentz26 | Steam 2.5 address profile in `data/base/fentz26_steam_2.5.0.json`; live RTTI layout; RE evidence |
| [CyberEngineTweaks](https://github.com/maximegmd/CyberEngineTweaks) | yamashi, Maxime, CET team | CET upstream (GPL-3.0); the CET modifications here are provided as source patches and build notes under `porting/cet/`; the macOS binary ships only as a GitHub Release asset (see Binary distribution below) |
| [codeman101 CET macOS port](https://github.com/codeman101/CyberEngineTweaks) | codeman101 | 2.5 macOS CET port (CET build lineage here) |
| [codeman101/RED4ext-macos](https://github.com/codeman101/RED4ext-macos) | codeman101 | 2.5 macOS loader lineage |
| [TweakXL](https://github.com/psiberx/cp2077-tweak-xl) | psiberx | TweakXL upstream |
| [ArchiveXL](https://github.com/psiberx/cp2077-archive-xl) | psiberx | ArchiveXL upstream; macOS 2.5 port in `porting/archivexl/` (tracked diff `archivexl-epic25-mac.diff`) |
| [Codeware](https://github.com/psiberx/cp2077-codeware) | psiberx | Codeware upstream; macOS changes tracked as `porting/codeware/codeware-epic25-mac.diff` |
| [cp2077-tweak-xl-macos](https://github.com/jackmaxwil/cp2077-tweak-xl-macos) / [fentz26](https://github.com/fentz26/cp2077-tweak-xl-macos) | jackmaxwil, fentz26 | macOS TweakXL builds/address library |
| [cp2077-archive-xl-macos](https://github.com/jackmaxwil/cp2077-archive-xl-macos) / [fentz26](https://github.com/fentz26/cp2077-archive-xl-macos) | jackmaxwil, fentz26 | macOS ArchiveXL builds/address library; port lineage for `porting/archivexl/` (base commit `033f7ec`) |
| **ArchiveXL macOS 2.5 port** (`porting/archivexl/`) | this repository, on the psiberx/jackmaxwil/fentz26 ArchiveXL lineage | Tracked diff `archivexl-epic25-mac.diff`: 2.5 `.xl` archive scope; `worldStreamingSector`/`worldCompiledSector` layout with RTTI-validated `PatchSector`; `StreamingSector_PostLoad` hook (`1:0x4aaa3d0`, DB correction 3972601611); streaming-block merging ON by default (`ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out); `HideNodeSetup`/`HideCookedMeshInnerNode`/`HideInstancedMeshInnerNode`; wardrobe `SlotsReadGuard` deadlock fix; skinned-component layout fix for the SDK headers (`sdk-macos-2.5-skinned-layout.diff`); `QuestPhase` and `RegisterSpots` still fail-closed off |
| [codeman101 RED4ext-macos v0.3.0](https://github.com/codeman101/RED4ext-macos/releases/tag/v0.3.0) | codeman101 | Standard 2.5 bundle; Steam 2.5 DB in `data/base/codeman101_v0.3.0_steam_2.5.0.json`; standard Codeware 1.21.x |
| [mod_settings](https://github.com/jackhumbert/mod_settings) | jackhumbert | Mod Settings upstream; macOS arm64 0.2.30 rebuilt from tracked sources in `porting/modsettings/` |
| [cyberpunk2077-input-loader](https://github.com/jackhumbert/cyberpunk2077-input-loader) | jackhumbert | Input Loader upstream; credit for its `r6/input` merge mechanism, reimplemented without a plugin on macOS in `tools/input_loader_mac.py` |
| [RedData](https://github.com/rayshader/cp2077-red-data) | Louis Poirier (Rayshader) | RedData upstream (MIT); macOS arm64 0.11.1 rebuilt from source in `porting/reddata/` |
| [RedLib](https://github.com/psiberx/cp2077-red-lib) | psiberx | RedLib (RTTI definition macros), vendored copy with macOS fixes in `porting/reddata/deps/RedLib` |
| [simdjson](https://github.com/simdjson/simdjson) / [stduuid](https://github.com/mariusbancila/stduuid) | Daniel Lemire et al. / Marius Bancila | JSON parser (Apache-2.0) and UUID library (MIT) linked into the RedData port |
| [cp2077-red-filesystem](https://github.com/rayshader/cp2077-red-filesystem) | Louis Poirier (Rayshader) | RedFileSystem upstream (MIT); macOS arm64 0.16.1 rebuilt from source in `porting/redfilesystem/`; header-only RedData API pin from the rayshader/cp2077-red-data `api` branch |
| [cp2077-metalfx-denoiser](https://github.com/jackmaxwil/cp2077-metalfx-denoiser) | jackmaxwil (Cyberpunk 2077 macOS Modding Community) | MIT. `porting/macwall_observer/` (the measure-only observer plugin) ports its MetalTrace approach (runtime discovery of the private Metal driver classes, swizzle helper, internal-encoding guard, stage-boundary GPU timestamps); ported files carry a credit header |
| [VXpro](https://github.com/Ag3497120/VXpro) | Ag3497120 | MIT. `porting/macwall_observer/` follows its `vxprof` pattern for per-pass sample-buffer attachments (descriptor-form encoder swap) |
| [macmon](https://github.com/vladkens/macmon) | vladkens | MIT. `tools/perf_monitor.py` uses its GPU P-state-to-frequency convention and SMC value decoding (no code copied) |

### Pinned upstream revisions

The revisions the ports in this repository were built from (see each porting/*/README.md for rebuild steps):

- jackmaxwil/RED4ext.SDK-macos `a9df0f1`; fentz26/RED4ext.SDK-macos `game-2.5` `64c1cd0`
- codeman101/RED4ext-macos `c6bc501` (v0.3.0); codeman101/CyberEngineTweaks `macos-upstream` `b4a0e23`
- codeman101/cp2077-codeware `mac-v1-1.21` `e58683fb`; codeman101/RED4ext.SDK-macos `mac-next-sdk1212` `cc4ceeac`
- fentz26/cp2077-tweak-xl-macos `4ba4565`; fentz26/cp2077-archive-xl-macos `033f7ec` (base of the tracked `porting/archivexl/archivexl-epic25-mac.diff`)
- jackhumbert/mod_settings v0.2.30
- rayshader/cp2077-red-data v0.11.1 `94581f7`; psiberx/cp2077-red-lib `48cb21d4` (vendored for the RedData port); simdjson 5.4.1, stduuid v1.2.3
- rayshader/cp2077-red-filesystem v0.16.1 `722d013`; rayshader/cp2077-red-data `api` `26b9608` (header-only RedData API used by the RedFileSystem port)
- WisperingtoYou/cp2077-macos-modkit `1e3f003` (reference kit, Steam 2.3.1 — mechanisms read for reference only, no code borrowed)

The game-bundled redscript compiler (`scc`) and the official `archive`/`.xl` formats belong to the
game; no redscript compiler code or game assets are included here. `data/base/` holds the three
Steam-2.5 address databases named above (jackmaxwil, fentz26, codeman101 v0.3.0); the Epic 2.5.0
database in `data/epic25_db.json` is derived in this repository.

Game-derived address and offset data under `data/` (`epic25_db.json`, `anchors.json`,
`db_corrections.json`, `compat_rules.json`, `re_evidence.json`, `codeware_*`) was produced by this
project's own reverse engineering and is distributed under the repository's MIT license.

### Binary distribution

The framework binaries are distributed as GitHub Release assets (`macwall-frameworks-epic25-*.zip`),
not in this repository's source tree. Each framework's license file ships inside the bundle next to
its binary. The MIT-licensed frameworks carry no source obligation: their exact sources are the
pinned revisions above, and the local modifications are tracked in this repository under
`porting/`. Cyber Engine Tweaks is GPL-3.0 and is offered with complete corresponding source — a
source archive of the patched tree, plus the patches and build notes in `porting/cet/`.

**Release status:** the current bundle is `out/macwall-frameworks-epic25-v0.2.1.zip` (GitHub release
`v0.2.1-frameworks`, built 2026-12-23 from the framework stack installed and verified in game; zip
sha256 `bb8185bde1e492da525655f8b2b912d8502b6efa5792558109b00107129ca4be`). One wrapper folder
`frameworks-epic25-v0.2.1/`, 74 files including `README.txt` and `SHA256SUMS`: RED4ext 1.29.1
loader + Epic address database, and the eight frameworks TweakXL 1.11.4, ArchiveXL 1.27.4 (the
macOS port build), Codeware 1.21.2 (the R23 build), CET 1.38.1, Mod Settings 0.2.30, MacWall
Gateway 1.5.1, RedData 0.11.1 and RedFileSystem 0.16.1, each framework's licence next to its
binary. It never ships logs, backups, per-user state or user configs; v0.1.0 and
v0.2.0 are superseded; v0.2.1 differs from v0.2.0 only in ArchiveXL, whose v0.2.0 build made a male V bald. CET is
unchanged, so its corresponding-source asset `cet-macos-source-v0.1.0.tar.gz` stays valid as-is.

## Third-party mods

No mod archives or mod files are redistributed in this repository. Every mod is downloaded by the
user from Nexus Mods (or the author's own release page). `mods.yaml` is a recipe and transform
index — zip name, destination mapping, framework requirements, compatibility rules and in-game
gates — not a redistribution of the mods. Nexus mod IDs below come from the manifest's `nexus:`
field or from the Nexus download name recorded in its `zip:` field; author credits are the Nexus
author names recorded in the local metadata cache. No mod licence is asserted here.

| Mod | Manifest id | Nexus mod ID | Credit |
|---|---|---|---|
| 11 Deceptious-family mods | `deceptious_family_01`–`deceptious_family_11` | — | Deceptious |
| All Vanilla Clothes Atelier Store | `all_vanilla_clothes_atelier` | 5544 | ErenN77 |
| Always First Equip | `always_first_equip` | 2557 | DJ_Kovrik |
| Californication | `californication` | 7833 | Deceptious |
| Christmaspunk 2077 - Icy Frost | `icy_frost` | 40307 | pinkelectricity; FOMOD options selected via manifest `pick`, zip unmodified, not redistributed |
| Combined Cyberware | `combined_cyberware_tweaks` | 9605 | bloodaxis |
| Companion text lines, Companion voice lines | `companion_text_lines`, `companion_voice_lines` | — | names and authors withheld in the public copy |
| Custom Quickslots | `custom_quickslots` | 3096 | RMK |
| Cyberware-EX | `cyberware_ex` | 9429 | psiberx |
| Dark Future | `dark_future` | 16300 | Dark Fortune Teller |
| Deceptious Quest Core | `deceptious_quest_core` | 7831 | Deceptious |
| Deceptious Quest Core Utilities and Settings | `deceptious_quest_core_utilities` | 24404 | Deceptious |
| Early Smasher Key | `early_smasher_key` | 27462 | juiiicy00 |
| Encore | `encore` | 8413 | Deceptious |
| Equipment-EX | `equipment_ex` | 6945 | psiberx and DJ_Kovrik |
| Extra Iconics | `extra_iconics` | 15889 | Seijax |
| Faster Checkpoints | `faster_checkpoints` | 9724 | Deceptious |
| Hot Fuzz | `hot_fuzz` | 7832 | Deceptious |
| HUD Painter | `hud_painter` | 14935 | DJ_Kovrik |
| Idle Anywhere | `idle_anywhere` | 8038 | Deceptious |
| Immersive Bartenders | `immersive_bartenders` | 7203 | Deceptious |
| Immersive Bartenders - Dogtown | `immersive_bartenders_dogtown` | 10372 | Deceptious |
| Immersive First Person | `immersive_first_person` | 2675 | Bonaniki |
| Immersive Fixers | `immersive_fixers` | 15460 | Deceptious |
| Immersive Food Vendors | `immersive_food_vendors` | 7322 | Deceptious |
| Immersive Food Vendors - Dogtown | `immersive_food_vendors_dogtown` | 10393 | Deceptious |
| Immersive Rippers | `immersive_rippers` | 7064 | Deceptious |
| Immersive Rippers - Dogtown | `immersive_rippers_dogtown` | 10255 | Deceptious |
| Immersive Third Person - Best Of Both Worlds V2 | `immersive_third_person` | 32203 | CybrDrake |
| Immersive Timeskip | `immersive_timeskip` | 5115 | DJ_Kovrik |
| Immersive Vik | `immersive_vik` | 6794 | Deceptious |
| In-World Navigation | `in_world_navigation` | 4583 | Jack Humbert |
| Inventory Adjustments Hub | `inventory_adjustments_hub` | 19632 | svarmod |
| Level 80 CAP | `level_80_cap` | 15659 | DeepVision |
| Limited HUD | `limited_hud` | 2592 | DJ_Kovrik |
| Native Interactions Framework | `native_interactions` | 21422 | keanuWheeze |
| Native Settings UI | `native_settings_ui` | 3518 | keanuWheeze |
| Night City Alive - Lite (Standard Density) | `nca_lite` | 10395 | Katane |
| Preem Scopes | `preem_scopes` | 10021 | CyanideX |
| Realistic Map 4K | `realistic_map_4k` | 17811 | SvenVH |
| ResetAttributesAlwaysAvailable | `reset_attributes_always_available` | 9240 | yakuzadeso |
| Skip Intro Logos | `skip_intro_logos` | 10289 | heero139 |
| They Will Remember | `they_will_remember` | 19747 | Eris404 |
| Trigger Mode Control | `trigger_mode_control` | 13077 | Seijax |
| Unlocked Attachments | `unlocked_attachments` | — | yakuzadeso (TweakXL YAML) |
| VanillaPlus Series - AutoDrive Unleashed | `auto_drive_unleashed` | 41645 | Wiented |
| Virtual Atelier | `virtual_atelier` | 2987 | Pacings and djkovrik |
| Weeee (New H10 Exit) | `weeee_new_h10_exit` | 22334 | Deceptious |

RedData (`red_data`, 14139) and RedFileSystem (`red_file_system`, 13378) are dependency framework
plugins, not mods: they are credited in the upstream frameworks table above, and they have manifest
entries in `mods.yaml` (managed by the admission pipeline and the console) so their script staging
and status stay tracked there.

## Related projects surveyed (no code included)

These public macOS Cyberpunk modding projects were read for reference and comparison; no code from
them is included in this repository. A compact comparison table is in the project README.

| Project | Author | What it is | What was referenced |
|---|---|---|---|
| [cp2077-macos-modkit](https://github.com/WisperingtoYou/cp2077-macos-modkit) | WisperingtoYou | Steam 2.3.1 macOS modding kit: RED4ext 1.29.1, CET 1.37.1, Codeware 1.20.5, TweakXL 1.11.4, ArchiveXL 1.27.4, Input Loader 0.2.3, Mod Settings 0.2.21, redscript 0.5.31, gpuguard, IesRaceFix, exEntitySpawner shim, Swift launcher; reports ~600 mods tested | Mechanisms and patches read; origin of the virtual-`GetInputs()` fix used by Codeware here; documents the macOS `IType::FromString` signature |
| [nightcity-console-mac](https://github.com/ysrdevs/nightcity-console-mac) | ysrdevs | Native CET-style console / cheat menu / rebuilder for macOS (2.0.3 targets the 2.5.0 host): Metal overlay, item browser, teleport/cheats, bundled macOS RED4ext, ArchiveXL, TweakXL, scoped Codeware, Input Loader, Mod Settings and redscript compiler, selected Lua mods, optional Equipment-EX/Cyberware-EX | Technical notes on 2.5; its installed 2.5 framework/loader environment was used for validation |
| [cp2077-macos-input-fix](https://github.com/tobiasbarthold/cp2077-macos-input-fix) | tobiasbarthold | `tweakdb.bin` slide-camera patch tool; diagnostics of macOS Game Mode synchronous CGEventTap input stalls; MonitorControl Game-Mode agent | CGEventTap / Game Mode stall survey |
| [NightCity-Mod-Manager](https://github.com/chenxi101217/NightCity-Mod-Manager) | chenxi101217 | Swift mod manager for Apple Silicon (3.0.0-rc.3): preview/plan install, dependency check, rollback history, packages conversion for native Steam Mac; native setup installs redscript 0.5.32 + RED4ext codeman101 0.3.0; also a CrossOver profile for the Windows edition | Surveyed for comparison; no code used |
| [cp2077-macos-archive-loader](https://github.com/JoshuSnuff/cp2077-macos-archive-loader) | JoshuSnuff | v0.1.3 archive loader for macOS that patches official `.archive` files at launch and restores them after; offline TweakDB edits; no ArchiveXL; targets GOG 2.5.0; stack: RED4ext 1.29.1 (memaxo port), Frida Gadget, redscript 0.5.31, Input Loader 1.0 | 2.5.0 peer-build survey; its `App::Destruct` teardown note |
| [cyberpunk-mac-modding](https://github.com/HeyImBG/cyberpunk-mac-modding) | HeyImBG | Field guide (docs + 5 small example `.script` mods) for native Mac 2.5.0: states native Mac 2.5.0 runs `.script` (official redscript) + JSON tweaks rather than Windows DLL frameworks; alternative Windows path via Heroic + GPTK | Pause-menu keybinding fallback |
| [cp2077-mac-port](https://github.com/andr0s/cp2077-mac-port) | andr0s | Native macOS builds of RED4ext, CET, TweakXL, ArchiveXL, Codeware, AudioXL and redscript from reviewed sources by one script; tested on Steam 2.5.0 (BT-7274 quest example); Mod Settings not ported; C++ source ports + guide | Surveyed for comparison; no code used |

## Trademark and affiliation

Cyberpunk 2077 is a trademark of CD PROJEKT S.A. This project is unofficial, is not
affiliated with or endorsed by CD PROJEKT RED, and ships no game content.
