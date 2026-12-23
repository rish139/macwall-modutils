<p align="center">
  <img src="docs/assets/macwall/banner.svg" alt="MACWALL: epic 2.5 macOS toolkit, 8 frameworks, 56 mods, 50 untouched, 0 attach failures" width="100%">
</p>

<p align="center">
  <a href="#requirements"><img src="https://img.shields.io/badge/macOS-Apple%20Silicon-FCEE0A?style=for-the-badge&logo=apple&logoColor=white&labelColor=0A0C10" alt="macOS on Apple Silicon"></a>
  <a href="#requirements"><img src="https://img.shields.io/badge/Cyberpunk%202077-2.5.0%20%C2%B7%20Epic-FCEE0A?style=for-the-badge&labelColor=0A0C10" alt="Cyberpunk 2077 2.5.0, Epic Games Store"></a>
  <a href="#framework-stack"><img src="https://img.shields.io/badge/frameworks-8%20ported-51E2EA?style=for-the-badge&labelColor=0A0C10" alt="8 frameworks ported"></a>
  <a href="#mods"><img src="https://img.shields.io/badge/mods-56%20installed-85EE9F?style=for-the-badge&labelColor=0A0C10" alt="56 mods installed"></a>
  <a href="https://github.com/rish139/macwall-modutils/releases"><img src="https://img.shields.io/github/v/release/rish139/macwall-modutils?style=for-the-badge&label=bundle&color=AE90E3&labelColor=0A0C10" alt="Latest framework bundle"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-969AA4?style=for-the-badge&labelColor=0A0C10" alt="MIT licence"></a>
</p>

<p align="center">
  <b>A macOS modding toolkit for Cyberpunk 2077 on the Epic Games Store 2.5.0 build — Apple Silicon.</b><br>
  <sub>Epic build only for now — <a href="#other-game-builds">help bring it to Steam, GOG and the Mac App Store</a>.</sub>
</p>

<p align="center">
  <a href="#screens">Screens</a> ·
  <a href="#at-a-glance">At a glance</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#whats-inside">What's inside</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#mods">Mods</a> ·
  <a href="#get-involved">Get involved</a> ·
  <a href="#documentation">Docs</a>
</p>

> [!TIP]
> **The core idea: Windows mods stay exactly as their authors ship them.** macOS fixes live in the
> platform layers below the mod — guards, framework ports and declarative rules — never in the mod's
> own files ([porting philosophy, § 0](docs/WINDOWS_TO_MACOS_PORTING.md)).

MACWALL is the macwall-modutils repository: a native guard plugin (**MacWall Gateway**), framework
port sources and patches (ArchiveXL, Mod Settings, Codeware, Cyber Engine Tweaks, RedData,
RedFileSystem and a plugin-less Input Loader), evidence-gated declarative compatibility rules, a
manifest-driven admission and verification pipeline, and an Epic-specific address database together
with the reverse-engineering tooling that produced it. On top sits **MACWALL-TUI**, a terminal
console over the same state.

> [!NOTE]
> **MACWALL ships no mods.** It ships tools, plus a prebuilt framework stack so a setup is easy to
> provision. The 56 mods in this README are my own tested set, not a bundle and not a requirement:
> you choose your mods, download them from their authors, and nothing installs until you apply it.

## Screens

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/macwall/macwall-hero.png" alt="MACWALL hero page">
      <p align="center"><b>Hero</b> · launch and health checks</p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/macwall/macwall-overview.png" alt="MACWALL overview page">
      <p align="center"><b>Overview</b> · system dossier, frameworks, recent boots</p>
    </td>
  </tr>
</table>

Every screen, keybinding and developer command is in [docs/MACWALL.md](docs/MACWALL.md).

## At a glance

<table>
  <tr>
    <td align="center" width="16%"><h3>8</h3><sub>frameworks<br>ported to arm64</sub></td>
    <td align="center" width="16%"><h3>56</h3><sub>mods installed,<br>53 verified in play</sub></td>
    <td align="center" width="16%"><h3>50</h3><sub>of them untouched,<br>byte for byte</sub></td>
    <td align="center" width="16%"><h3>0</h3><sub>framework<br>attach failures</sub></td>
    <td align="center" width="16%"><h3>~8 s</h3><sub>boot to the<br>main menu</sub></td>
    <td align="center" width="16%"><h3>354</h3><sub>verified anchors<br>of 831 DB entries</sub></td>
  </tr>
</table>

## How it works

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'ui-monospace, SFMono-Regular, Menlo, monospace','fontSize':'14px','primaryColor':'#14171D','primaryTextColor':'#E6E8EE','primaryBorderColor':'#FCEE0A','lineColor':'#969AA4','clusterBkg':'#0F1218','clusterBorder':'#464A54','titleColor':'#FCEE0A','edgeLabelBackground':'#0F1218'}}}%%
flowchart TB
  subgraph MODS["Windows mods · untouched"]
    Z["mod zips<br/>redscript · Lua · TweakXL YAML · .archive · .xl"]
  end
  subgraph KIT["MACWALL toolkit"]
    M["mods.yaml<br/>install recipe"] --> A
    R["compatibility rules<br/>evidence-gated, declined when ungrounded"] --> A
    A["admission pipeline<br/>path mapping · rules · tweak_lint · input merge · scc · preflight · snapshot"]
  end
  subgraph PLAT["macOS platform layer"]
    F["8 frameworks on arm64<br/>TweakXL · ArchiveXL · Codeware · CET · Mod Settings<br/>RedData · RedFileSystem · MacWall Gateway"]
    L["RED4ext 1.29.1 loader<br/>Epic address database · 354 verified anchors"]
    F --> L
  end
  G["Cyberpunk 2077 2.5.0 · Epic Games Store · arm64"]
  Z --> A --> G
  L --> G
```

Every fix goes to the lowest layer that can express it, and moves up only when the layer below
cannot own the problem ([the layers, in full](docs/WINDOWS_TO_MACOS_PORTING.md)):

| | Layer | What it owns | Example |
|:-:|---|---|---|
| **0** | MacWall Gateway guards | macOS-only native crashes and deadlocks in engine code, with generic predicates — never mod-specific logic | guard #2 `attach-controller-lock`: ink byte-lock deadlock → skip + log |
| **1** | Framework ports | the platform gaps every mod depends on: address tables, ABI shapes, enum ordinals, RTTI registration, script provisioning, input merging, archive scope and streaming blocks | ArchiveXL 2.5 `.xl` archive scope and `SlotsReadGuard` |
| **1.5** | Declarative rules | evidence-gated transforms on a matching mod's staged files, each with an `expect` guard | `file-edit.immersivetimeskip-replace-timeskip` |
| **2** | The mod itself | only when the mod's code is genuinely broken on 2.5, always declared on its manifest entry — 6 of the 56 mods | `AlwaysFirstEquipShim.reds` compile shim |

## What's inside

<table>
  <tr>
    <td width="50%" valign="top">
      <h4>🛡️ MacWall Gateway 1.5.1</h4>
      Native arm64 guard plugin built from this repo: three guards for engine crashes, a liveness
      watchdog, an inter-plugin broker and an admission gateway. Every guard is gated on the game's
      image UUID.<br><sub><a href="porting/macwall_gateway/">porting/macwall_gateway/</a> ·
      <a href="docs/MACWALL.md">docs/MACWALL.md</a></sub>
    </td>
    <td width="50%" valign="top">
      <h4>🧩 Framework ports</h4>
      Sources, patches and notes for the stack: a tracked ArchiveXL macOS 2.5 port, the full Mod
      Settings overlay, Codeware and CET patches, RedData and RedFileSystem rebuilt from upstream,
      and a plugin-less Input Loader.<br><sub><a href="porting/">porting/</a> ·
      <a href="tools/input_loader_mac.py">tools/input_loader_mac.py</a></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h4>⚖️ Compatibility rule engine</h4>
      Evidence-gated rules with applicability predicates and <code>expect</code> guards. A rule that
      cannot be grounded is recorded as <code>declined</code> with its reason, never guessed.<br>
      <sub><a href="data/compat_rules.json">data/compat_rules.json</a> ·
      <code>tools/macwall_rules.py</code> · <code>tools/macwall_reconcile.py</code></sub>
    </td>
    <td width="50%" valign="top">
      <h4>📦 Admission and removal pipeline</h4>
      Path translation, atomic staging, rules, <code>tweak_lint</code>, input merge, <code>scc</code>,
      preflight, a targeted snapshot, a verbatim report and an atomic status rewrite. Removal
      snapshots first and recompiles the script cache.<br><sub><code>tools/macwall_admit.py</code> ·
      <code>tools/macwall_remove.py</code> · <code>tools/manifest_status.py</code></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h4>🖥️ MACWALL-TUI console</h4>
      A Rust + ratatui terminal UI with Hero, Overview, Mods, Nexus and Perf pages, driving the
      same tools: launch, health checks, manifest status, held upgrades, boot history, and game
      settings presets checked against the game's own benchmark runs. The Perf page and
      <code>tools/perf_bench.py</code> apply settings presets and measure; the MacWall Observer plugin
      (<code>porting/macwall_observer/</code>) is a measure-only observer, not an optimizer today; optimization work, in
      that plugin or a separate one, is an open and undecided possibility.<br>
      <sub><a href="tui/">tui/</a> · binary <code>macwall-tui</code></sub>
    </td>
    <td width="50%" valign="top">
      <h4>🔎 Read-only Nexus explorer</h4>
      With an API key: a local index, tier classification, an on-request version probe and an image
      cache. Nothing is downloaded or installed from Nexus.<br><sub><code>tools/nexus_index.py</code> ·
      <code>tools/nexus_files.py</code> · <code>tools/nexus_media.py</code></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h4>🧭 Epic address database</h4>
      354 verified anchors of 831 entries, derived for this exact binary, with the reverse-engineering
      and scoring tools that produced them.<br><sub><a href="data/epic25_db.json">data/epic25_db.json</a> ·
      <a href="data/anchors.json">data/anchors.json</a> · <a href="docs/ANCHORS.md">docs/ANCHORS.md</a></sub>
    </td>
    <td width="50%" valign="top">
      <h4>✅ Static checks and scripts</h4>
      <code>tweak_lint</code>, <code>table_lint</code>, <code>hook_preflight</code>,
      <code>plugin_loadcheck</code> and <code>gen_tables</code> orchestrated by <code>preflight.py</code>;
      install, verify, snapshot, restore and launch scripts. The installers check the game build
      first and refuse any other.<br><sub><a href="tools/">tools/</a> · <a href="scripts/">scripts/</a></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h4>🗂️ Game state history</h4>
      A hidden git database of the game folder's mod-relevant state: classified status, tagged
      snapshots before and after every admit, remove and TUI launch, and a plan-first restore with a
      safety snapshot that never rewrites history.<br><sub><code>tools/macwall_state.py</code> ·
      <code>data/game_state.json</code> · <a href="docs/MACWALL.md">docs/MACWALL.md</a></sub>
    </td>
    <td width="50%" valign="top">
      <h4>🩺 Session reports and MacWall Recorder</h4>
      After every console launch a report says what broke and what is new: crashes with function names,
      plugins that did not load, missing files, skipped quest entries. The optional recorder plugin adds
      crash stacks, freezes and characters built from wrong model files. A layout check finds wrong SDK
      types before a plugin is built.<br><sub><code>tools/run_report.py</code> ·
      <code>tools/layout_audit.py</code> · <a href="porting/macwall_recorder/">porting/macwall_recorder/</a></sub>
    </td>
  </tr>
</table>

> [!NOTE]
> **Deliberately out of scope.** No automatic mod downloads (the Nexus key is for read-only catalog
> queries; you fetch mods yourself). Windows-native `.dll` payloads are not loaded — they are refused
> or excluded, and the rest of the mod is free to work. Packed UI widgets are not rewritten: a widget
> that must use a different controller class needs its archive repacked.

## Requirements

> [!IMPORTANT]
> **One exact game build.** Cyberpunk 2077 from the Epic Games Store, version **2.5.0**,
> `CFBundleVersion` **5814786**, Mach-O UUID **C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6**. The install
> scripts, the address database and the gateway's guards are all gated on this binary and refuse
> anything else: `scripts/install_epic.sh` exits on a UUID or `CFBundleVersion` mismatch, and
> MacWall Gateway checks the image UUID before attaching any hook.

**Platform.** macOS on Apple Silicon (arm64). The native builds target macOS 15.5 as the deployment
floor.

### Framework stack

> [!WARNING]
> **Update from bundle v0.2.0.** Its ArchiveXL makes a male V bald on the older hairstyles and has the same fault in
> clothing and face parts. v0.2.1 fixes it and changes nothing else. Run `./scripts/install_frameworks.sh` again; your
> settings are kept.

The framework stack is the only thing MACWALL distributes, and only so a setup is easy to provision.
It ships as a GitHub Release bundle, **`macwall-frameworks-epic25-v0.2.1.zip`** (release
[`v0.2.1-frameworks`](https://github.com/rish139/macwall-modutils/releases)), built by
`scripts/build_bundle.sh` from the frameworks installed and verified in game and from the pinned
upstream revisions in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). It holds RED4ext with the
Epic address database and the eight frameworks below, each licence next to its binary, plus a
`SHA256SUMS` file; it never ships logs, backups, per-user state or settings files.
`scripts/install_frameworks.sh` installs it under `$GAME/red4ext/`. To build from source instead,
the frameworks ported here document their builds in the `porting/*/README.md` files, and the rest
come from the pinned upstream revisions. The versions the manifest, rules and console are pinned
against live in [data/frameworks.json](data/frameworks.json):

| Component | Version | Notes in this repo |
|---|---|---|
| RED4ext loader | 1.29.1 | macOS 2.5 lineage |
| TweakXL | 1.11.4 | macOS 2.5 build |
| ArchiveXL | 1.27.4 | [porting/archivexl/](porting/archivexl/README.md) — macOS 2.5 port with tracked diff `archivexl-epic25-mac.diff`: 2.5 `.xl` scope, streaming-block merging on by default, sector hide fix, wardrobe deadlock fix, skinned-component layout fix (bald male V); `QuestPhase`/`RegisterSpots` stay off |
| Codeware | 1.21.2 | [porting/codeware/](porting/codeware/README.md) — tracked diff against the macOS fork |
| Cyber Engine Tweaks | 1.38.1 | [porting/cet/](porting/cet/README.md) — build notes and clipboard patch |
| Mod Settings | 0.2.30 | [porting/modsettings/](porting/modsettings/README.md) — full macOS port sources, built by `scripts/build_modsettings.sh` |
| MacWall Gateway | 1.5.1 | [porting/macwall_gateway/](porting/macwall_gateway/) — built from this repo |
| RedData | 0.11.1 | [porting/reddata/](porting/reddata/README.md) — dependency plugin (JSON + UUID natives) rebuilt from upstream source |
| RedFileSystem | 0.16.1 | [porting/redfilesystem/](porting/redfilesystem/README.md) — dependency plugin (file-I/O natives) rebuilt from upstream source |
| Input Loader | — | no plugin: [tools/input_loader_mac.py](tools/input_loader_mac.py) merges `r6/input/*.xml` fragments into the game's input configs statically |

<details>
<summary><b>Tooling</b> — Python 3, bash, CMake + Ninja, Rust (console only), an optional Nexus key</summary>

- **Python 3** — bash and Python drive everything. Most `tools/*.py` are stdlib-only; extras are
  needed only by specific tools: **PyYAML** for `tools/tweak_lint.py` (`tools/macwall_admit.py`
  uses it when present and falls back to a built-in parser), **numpy**, **lief** and **capstone** for the
  dylib stages of `tools/preflight.py` (via `tools/hook_preflight.py`), `numpy` + `msgpack` for
  `tools/image_index.py`.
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

</details>

## Quick start

**1 · Prepare the game.** Detect the Epic install, gate the build, install the address database,
config and the modded launcher, and report the framework-stack status.

```bash
git clone https://github.com/rish139/macwall-modutils.git
cd macwall-modutils
./scripts/install_epic.sh
```

<details>
<summary>What <code>install_epic.sh</code> does and never does</summary>

It finds the game through `scripts/detect_epic.sh`; pass a path as an argument or set
`GAME_DIR=/path/to/Cyberpunk2077` to override. It refuses a different build, backs up every file it
replaces under `$GAME/_modkit_backup/`, and never writes `r6/cache/final.redscripts`.
`--verify-only` runs every check with no writes. It does not install the framework stack: it reports
which of its components it found under `$GAME/red4ext/` (loader, TweakXL, ArchiveXL, Codeware, CET,
Mod Settings), and installs MacWall Gateway when that has been built.

</details>

**2 · Install the framework stack** from the latest GitHub Release (via `gh`), or pass
`--bundle <path>` for a manual download.

```bash
./scripts/install_frameworks.sh
```

<details>
<summary>What <code>install_frameworks.sh</code> checks, keeps and skips</summary>

It gates the same build, requires all eight framework folders in the bundle, and checks the bundle's
`SHA256SUMS` before writing anything (a mismatch stops the install). It installs the payload under
`$GAME/red4ext/`, backs up every file it replaces under `$GAME/_modkit_backup/frameworks-<stamp>/`,
never installs per-user state (`Codeware/Persistent/`, CET `mods/`), and keeps your existing
settings files (`mod_settings/user.ini`; CET `config.json`, `bindings.json`, `layout.ini`,
`persistent.json`). It never touches `r6/`, `Mods`, the launcher or `config.ini`. `--verify-only`
runs the gate, `codesign --verify` and the stack status check with no writes.
`./scripts/build_bundle.sh <version>` rebuilds a bundle from an installed stack.

</details>

**3 · Build MacWall Gateway** (needs the macOS RED4ext SDK headers in `upstream/RED4ext.SDK-macos`).

```bash
cmake -S porting/macwall_gateway -B out/macwall-gateway-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out/macwall-gateway-build
codesign --force --sign - out/macwall-gateway-build/macwall_gateway.dylib
./scripts/install_epic.sh          # re-run to install the built dylib into red4ext/plugins/macwall_gateway/
```

**4 · Add a mod.** Put its zip in `zips/` (repo-local, gitignored), `~/Downloads`, or a directory
named by `ZIPS_DIR`, then plan and apply it by manifest id.

```bash
python3 tools/macwall_admit.py --list
python3 tools/macwall_admit.py --plan always_first_equip
python3 tools/macwall_admit.py --apply always_first_equip
python3 tools/macwall_admit.py --zip ~/Downloads/SomeMod-1234-1-0.zip --apply <manifest-id>
python3 tools/macwall_admit.py --apply <manifest-id> --boot   # also print the manual boot/classify commands
```

`--apply` snapshots first (targeted by default: only the paths it writes), stages atomically, runs
the compatibility rules, `tweak_lint`, the input merge, `scc` and preflight, and writes a verbatim
report. It never launches the game.

**5 · Check the install and the rule set.**

```bash
python3 tools/macwall_reconcile.py --check
./scripts/verify.sh
```

`verify.sh` is read-only: binary UUID, address-DB counts, the eight frameworks with `codesign --verify`,
and the modded script cache. `r6/cache/modded/final.redscripts` is produced by the first `--apply`
of an `scc: true` mod — the vanilla blob is never touched — and `verify.sh` reports it as MISSING
until then.

**6 · Open the console.**

```bash
./scripts/macwall.sh               # builds tui/target/release/macwall-tui when missing or stale, then runs it
./tui/target/release/macwall-tui --help
```

**7 · Remove a mod, or roll back.**

```bash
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

## Mods

> [!TIP]
> **This is a known-working list, not a compatibility list.** Every mod here was installed through the
> pipeline and runs in game on this build. 53 of the 56 are verified in play; Early Smasher Key and the two companion
> line mods load clean, but what they add has not been checked. It marks how far testing has reached, not where support
> ends: many more mods are likely to just work. [Tried one that isn't here? Report it.](#get-involved)

**Your mods, your list.** You don't have to use this set, or any of it. [mods.yaml](mods.yaml) is the
manifest the tools and the console read; its entries are worked examples, and nothing in it installs
until you run `tools/macwall_admit.py --apply <id>` with a zip you downloaded yourself. Remove the
entries you don't want and add your own (the admit and remove tools also take `--config <file>` for a
separate manifest). When a local full manifest exists at `private/mods.full.yaml` (gitignored), the
tools and the console prefer it over `mods.yaml`; `python3 tools/manifest_public.py` regenerates the
tracked public `mods.yaml` from it and `--check` verifies the copy (`local_only: true` entries stay
out of the public file). No mod files are distributed here.

Most mods need nothing of their own: 50 of these 56 run byte for byte as their authors ship them.
Adding the 15 Deceptious-family mods and HUD Painter came down to two real pieces of work: finding
why ArchiveXL's node deletion crashed save loads, and porting RedData and RedFileSystem to arm64
safely (plus the Codeware name and state fixes behind HUD Painter's presets). Those 16 mods
themselves needed no changes: one wall Weeee is meant to remove still stands while its slide works,
and HUD Painter's apparent colour problem turned out not to be real. A mod that is redscript, Lua,
TweakXL YAML, `.archive` or `.xl` has a good chance of working as shipped; one that carries a
Windows `.dll` needs an arm64 port first.

The manifest [mods.yaml](mods.yaml) holds **61 entries: 58 `installed`** — 56 mods plus the 2
dependency framework plugins (RedData and RedFileSystem) — **0 `staged` and 3 `deferred`**. The
status vocabulary is only `installed`, `staged` and `deferred`. The console hides the 2 dependency
frameworks and presents **59 mods: 56 installed · 3 deferred**. Every installed mod's in-game
verification gate and its recorded result live on its own manifest entry.

| | Category | Installed |
|:-:|---|---|
| 🗺️ | **Quests & world**<br><sub>27 mods</sub> | [Californication](https://www.nexusmods.com/cyberpunk2077/mods/7833) · [Deceptious Quest Core](https://www.nexusmods.com/cyberpunk2077/mods/7831) · [Deceptious Quest Core Utilities and Settings](https://www.nexusmods.com/cyberpunk2077/mods/24404) · [Encore](https://www.nexusmods.com/cyberpunk2077/mods/8413) · [Hot Fuzz](https://www.nexusmods.com/cyberpunk2077/mods/7832) · [Weeee (New H10 Exit)](https://www.nexusmods.com/cyberpunk2077/mods/22334) · 11 Deceptious-family mods · [Immersive Bartenders](https://www.nexusmods.com/cyberpunk2077/mods/7203) · [Immersive Bartenders - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10372) · [Immersive Fixers](https://www.nexusmods.com/cyberpunk2077/mods/15460) · [Immersive Food Vendors](https://www.nexusmods.com/cyberpunk2077/mods/7322) · [Immersive Food Vendors - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10393) · [Immersive Rippers](https://www.nexusmods.com/cyberpunk2077/mods/7064) · [Immersive Rippers - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10255) · [Immersive Vik](https://www.nexusmods.com/cyberpunk2077/mods/6794) · 2 companion line mods (names withheld) |
| ⚔️ | **Weapons & cyberware**<br><sub>7 mods</sub> | [Always First Equip](https://www.nexusmods.com/cyberpunk2077/mods/2557) · [Combined Cyberware](https://www.nexusmods.com/cyberpunk2077/mods/9605) · [Cyberware-EX](https://www.nexusmods.com/cyberpunk2077/mods/9429) · [Extra Iconics](https://www.nexusmods.com/cyberpunk2077/mods/15889) · [Preem Scopes](https://www.nexusmods.com/cyberpunk2077/mods/10021) · [Trigger Mode Control](https://www.nexusmods.com/cyberpunk2077/mods/13077) · [Unlocked Attachments](https://www.nexusmods.com/cyberpunk2077/mods/28540) |
| 🌆 | **Gameplay & world systems**<br><sub>8 mods</sub> | [Dark Future](https://www.nexusmods.com/cyberpunk2077/mods/16300) · [Faster Checkpoints](https://www.nexusmods.com/cyberpunk2077/mods/9724) · [Level 80 CAP](https://www.nexusmods.com/cyberpunk2077/mods/15659) · [Night City Alive - Lite (Standard Density)](https://www.nexusmods.com/cyberpunk2077/mods/10395) · [ResetAttributesAlwaysAvailable](https://www.nexusmods.com/cyberpunk2077/mods/9240) · [They Will Remember](https://www.nexusmods.com/cyberpunk2077/mods/19747) · [VanillaPlus Series - AutoDrive Unleashed](https://www.nexusmods.com/cyberpunk2077/mods/41645) · [Early Smasher Key](https://www.nexusmods.com/cyberpunk2077/mods/27462) (loads clean; keycard not tried yet) |
| 🎥 | **Camera & immersion**<br><sub>4 mods</sub> | [Immersive First Person](https://www.nexusmods.com/cyberpunk2077/mods/2675) · [Immersive Third Person - Best Of Both Worlds V2](https://www.nexusmods.com/cyberpunk2077/mods/32203) · [Immersive Timeskip](https://www.nexusmods.com/cyberpunk2077/mods/5115) · [Idle Anywhere](https://www.nexusmods.com/cyberpunk2077/mods/8038) |
| 👗 | **Wardrobe, stores & inventory**<br><sub>4 mods</sub> | [All Vanilla Clothes Atelier Store](https://www.nexusmods.com/cyberpunk2077/mods/5544) · [Equipment-EX](https://www.nexusmods.com/cyberpunk2077/mods/6945) · [Inventory Adjustments Hub](https://www.nexusmods.com/cyberpunk2077/mods/19632) · [Virtual Atelier](https://www.nexusmods.com/cyberpunk2077/mods/2987) |
| 🎨 | **UI, HUD & visuals**<br><sub>6 mods</sub> | [Christmaspunk 2077 - Icy Frost](https://www.nexusmods.com/cyberpunk2077/mods/40307) · [HUD Painter](https://www.nexusmods.com/cyberpunk2077/mods/14935) · [Limited HUD](https://www.nexusmods.com/cyberpunk2077/mods/2592) · [Native Settings UI](https://www.nexusmods.com/cyberpunk2077/mods/3518) · [Skip Intro Logos](https://www.nexusmods.com/cyberpunk2077/mods/10289) · [Custom Quickslots](https://www.nexusmods.com/cyberpunk2077/mods/3096) |

<sub>Each name links to the mod's Nexus page. Versions, manifest ids and per-mod caveats are in the
expandable sections below.</sub>

### How the set installs

- **50 of the 56 installed mods run with their own files untouched, byte for byte** — 18 need no
  fixes, 26 needed our framework/port fixes, and 6 needed installer-side handling only
  (`dark_future`, `trigger_mode_control`, `limited_hud` and `custom_quickslots`: input XML merge; `icy_frost`: FOMOD
  option pick; `companion_voice_lines`: an archive outside the usual folder).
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

<details>
<summary><b>Recorded caveats</b> — the mods with a known limit or install note, and why</summary>

- **Cyberware-EX / Equipment-EX** — 1.5.6 and 1.2.9 are installed and working; the 1.7.0 / 1.3.1
  zips declare framework minimums above the installed stack (TweakXL 1.12.x, Codeware 1.21.3+,
  ArchiveXL 1.28.8) and are held for a combined framework-upgrade pass. The console keeps
  proposing those upgrades; they are not a blocker and not deferred.
- **Early Smasher Key and the two companion line mods** — installed and loading clean; the keycard, text and voice
  lines themselves have not been checked in play.
- **Immersive Rippers** — ArchiveXL on this build cannot apply one of its map edits, so a few surgical-chair parts
  should stay visible in one place; the rest of the mod works.
- **Dark Future / They Will Remember** — 30 quest entries (12 and 18) are not loaded, because ArchiveXL's `QuestPhase`
  merging is off on this port. Scenes that depend on them should not play; nobody has confirmed one missing in play.
- **Deceptious-family mods** — the first 15 were confirmed working in game on 2026-12-19; the 19 entries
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
- **Native Settings UI** — a CET Lua library installed as a mod entry, not a RED4ext plugin: the
  eight plugin frameworks in `data/frameworks.json` are unchanged.
- **Unlocked Attachments** — targets ranged-weapon blueprints only; a katana taking no attachments
  is expected behaviour.
- **All Vanilla Clothes Atelier Store** — an atelier store built on Virtual Atelier; stage it after
  `virtual_atelier`.
- **They Will Remember** — hub menu, kill counts and district messaging verified; the
  hostile-district warning row was not reachable on the recorded save.
- **Weeee (New H10 Exit)** — the slide is there and works; one wall the mod is meant to remove still
  stands on this build (cause not yet traced).

</details>

<details>
<summary><b>Full table</b> — all 56 installed mods with manifest ids and versions</summary>

| Mod | Manifest id | Version |
|---|---|---|
| 11 Deceptious-family mods | `deceptious_family_01`–`deceptious_family_11` | — |
| [All Vanilla Clothes Atelier Store](https://www.nexusmods.com/cyberpunk2077/mods/5544) | `all_vanilla_clothes_atelier` | 1.0 |
| [Always First Equip](https://www.nexusmods.com/cyberpunk2077/mods/2557) | `always_first_equip` | 2.2.3 |
| [Californication](https://www.nexusmods.com/cyberpunk2077/mods/7833) | `californication` | 3.1.2 |
| [Christmaspunk 2077 - Icy Frost](https://www.nexusmods.com/cyberpunk2077/mods/40307) | `icy_frost` | 1.1.5 |
| [Combined Cyberware](https://www.nexusmods.com/cyberpunk2077/mods/9605) | `combined_cyberware_tweaks` | 1.0.6 |
| Companion text lines (name withheld) | `companion_text_lines` | — |
| Companion voice lines (name withheld) | `companion_voice_lines` | — |
| [Custom Quickslots](https://www.nexusmods.com/cyberpunk2077/mods/3096) | `custom_quickslots` | 5.9.0 |
| [Cyberware-EX](https://www.nexusmods.com/cyberpunk2077/mods/9429) | `cyberware_ex` | 1.5.6 |
| [Dark Future](https://www.nexusmods.com/cyberpunk2077/mods/16300) | `dark_future` | 3.0.0 |
| [Deceptious Quest Core](https://www.nexusmods.com/cyberpunk2077/mods/7831) | `deceptious_quest_core` | 3.3.3 |
| [Deceptious Quest Core Utilities and Settings](https://www.nexusmods.com/cyberpunk2077/mods/24404) | `deceptious_quest_core_utilities` | 1.3.2 |
| [Early Smasher Key](https://www.nexusmods.com/cyberpunk2077/mods/27462) | `early_smasher_key` | 1.0.1 |
| [Encore](https://www.nexusmods.com/cyberpunk2077/mods/8413) | `encore` | 3.2.2 |
| [Equipment-EX](https://www.nexusmods.com/cyberpunk2077/mods/6945) | `equipment_ex` | 1.2.9 |
| [Extra Iconics](https://www.nexusmods.com/cyberpunk2077/mods/15889) | `extra_iconics` | 2.3.2 |
| [Faster Checkpoints](https://www.nexusmods.com/cyberpunk2077/mods/9724) | `faster_checkpoints` | 1.2.0 |
| [Hot Fuzz](https://www.nexusmods.com/cyberpunk2077/mods/7832) | `hot_fuzz` | 3.1.4 |
| [HUD Painter](https://www.nexusmods.com/cyberpunk2077/mods/14935) | `hud_painter` | 1.4.1 |
| [Idle Anywhere](https://www.nexusmods.com/cyberpunk2077/mods/8038) | `idle_anywhere` | 2.4.1 |
| [Immersive Bartenders](https://www.nexusmods.com/cyberpunk2077/mods/7203) | `immersive_bartenders` | 2.0.3 |
| [Immersive Bartenders - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10372) | `immersive_bartenders_dogtown` | 2.0.0 |
| [Immersive First Person](https://www.nexusmods.com/cyberpunk2077/mods/2675) | `immersive_first_person` | 2.2.0 |
| [Immersive Fixers](https://www.nexusmods.com/cyberpunk2077/mods/15460) | `immersive_fixers` | 1.4.1 |
| [Immersive Food Vendors](https://www.nexusmods.com/cyberpunk2077/mods/7322) | `immersive_food_vendors` | 1.2.2 |
| [Immersive Food Vendors - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10393) | `immersive_food_vendors_dogtown` | 1.2.1 |
| [Immersive Rippers](https://www.nexusmods.com/cyberpunk2077/mods/7064) | `immersive_rippers` | 2.6.2 |
| [Immersive Rippers - Dogtown](https://www.nexusmods.com/cyberpunk2077/mods/10255) | `immersive_rippers_dogtown` | 1.3.2 |
| [Immersive Third Person - Best Of Both Worlds V2](https://www.nexusmods.com/cyberpunk2077/mods/32203) | `immersive_third_person` | 2.0.1 |
| [Immersive Timeskip](https://www.nexusmods.com/cyberpunk2077/mods/5115) | `immersive_timeskip` | 2.2.3 |
| [Immersive Vik](https://www.nexusmods.com/cyberpunk2077/mods/6794) | `immersive_vik` | 2.1.0 |
| [Inventory Adjustments Hub](https://www.nexusmods.com/cyberpunk2077/mods/19632) | `inventory_adjustments_hub` | 1.5 |
| [Level 80 CAP](https://www.nexusmods.com/cyberpunk2077/mods/15659) | `level_80_cap` | 1.0.0 |
| [Limited HUD](https://www.nexusmods.com/cyberpunk2077/mods/2592) | `limited_hud` | 2.23.2 |
| [Native Settings UI](https://www.nexusmods.com/cyberpunk2077/mods/3518) | `native_settings_ui` | 1.97 |
| [Night City Alive - Lite (Standard Density)](https://www.nexusmods.com/cyberpunk2077/mods/10395) | `nca_lite` | 2.3.3 |
| [Preem Scopes](https://www.nexusmods.com/cyberpunk2077/mods/10021) | `preem_scopes` | 0.17.2 |
| [ResetAttributesAlwaysAvailable](https://www.nexusmods.com/cyberpunk2077/mods/9240) | `reset_attributes_always_available` | 1.0.0.8 |
| [Skip Intro Logos](https://www.nexusmods.com/cyberpunk2077/mods/10289) | `skip_intro_logos` | 2.5 |
| [They Will Remember](https://www.nexusmods.com/cyberpunk2077/mods/19747) | `they_will_remember` | 3.1 |
| [Trigger Mode Control](https://www.nexusmods.com/cyberpunk2077/mods/13077) | `trigger_mode_control` | 3.0.4 |
| [Unlocked Attachments](https://www.nexusmods.com/cyberpunk2077/mods/28540) | `unlocked_attachments` | 1.0.1.8 |
| [VanillaPlus Series - AutoDrive Unleashed](https://www.nexusmods.com/cyberpunk2077/mods/41645) | `auto_drive_unleashed` | 1.0.0 |
| [Virtual Atelier](https://www.nexusmods.com/cyberpunk2077/mods/2987) | `virtual_atelier` | 1.6.4 |
| [Weeee (New H10 Exit)](https://www.nexusmods.com/cyberpunk2077/mods/22334) | `weeee_new_h10_exit` | 2.0.5 |

</details>

### Deferred — not installed (3)

| Mod | Manifest id | Version | Why |
|---|---|---|---|
| [In-World Navigation](https://www.nexusmods.com/cyberpunk2077/mods/4583) | `in_world_navigation` | 0.1.25 | the Windows DLL draws the route arrows and its redscript declares the DLL's natives — needs an arm64 port first |
| [Native Interactions Framework](https://www.nexusmods.com/cyberpunk2077/mods/21422) | `native_interactions` | 1.1.5 | declares ArchiveXL 1.28.0 and CET 1.38.1 minimums (installed ArchiveXL is 1.27.4) and assumes `entSpawner` is installed |
| [Realistic Map 4K](https://www.nexusmods.com/cyberpunk2077/mods/17811) | `realistic_map_4k` | 1.0.0 | map flicker and stutter on this Mac renderer while the vanilla map stays smooth; the archive is kept aside, and a 16K variant is not a fix |

## Get involved

Of the public macOS Cyberpunk projects I have surveyed ([listed under Credits](#credits)), MACWALL runs
the broadest stack — eight frameworks and 56 installed mods — but it runs on one build, and it has one
maintainer. Cloning it and using it is fine. Working on it together is better: that is what will make
it last.

<table>
  <tr>
    <td width="33%" valign="top">
      <h4>🧪 Try a mod and report</h4>
      Install a mod that isn't on the list and say how it went: works, works with issues, or fails.
      Every report widens the known-working list.<br><br>
      <a href="https://github.com/rish139/macwall-modutils/issues/new?template=mod-report.yml"><b>Report a mod →</b></a>
    </td>
    <td width="33%" valign="top">
      <h4>🎮 Bring it to your build</h4>
      Own Cyberpunk 2077 on Steam, GOG or the Mac App Store? Help derive and verify that build, and
      MACWALL can run there too.<br><br>
      <a href="https://github.com/rish139/macwall-modutils/issues/new?template=other-build.yml"><b>Offer a build →</b></a>
    </td>
    <td width="33%" valign="top">
      <h4>🔧 Build it with me</h4>
      Port a framework or a DLL mod (In-World Navigation is waiting), take an open item, or improve the
      tools and docs. Issues and pull requests are welcome.<br><br>
      <a href="CONTRIBUTING.md"><b>How to contribute →</b></a>
    </td>
  </tr>
</table>

### Other game builds

Everything native here is gated on addresses derived for one executable, the Epic 2.5.0 build.
Supporting another build means deriving its address database and re-verifying the guards and ports
on it — the same process this repo went through for Epic, written up in the
[porting playbook](docs/WINDOWS_TO_MACOS_PORTING.md). If you own the Steam, GOG or Mac App Store build
on macOS and would like MACWALL on it, [open an other-build issue](https://github.com/rish139/macwall-modutils/issues/new?template=other-build.yml)
and we can work through it together.

> [!NOTE]
> **No game files change hands.** Game binaries can't be shared, and the work doesn't need them to
> be: the tools read the binary on your own Mac and print build ids, addresses and logs, and those
> are what we exchange.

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

### Open items

- CET: `SharedTargetOwner` 2.3.1 RVAs; `Query` reports 1.38.0.
- Lag case (dense crowds).
- In-World Navigation arm64 DLL port.
- Framework-bump campaign (TweakXL 1.12.x / ArchiveXL 1.28.x / Codeware 1.21.4) unlocks
  Cyberware-EX 1.7.0, Equipment-EX 1.3.1 and Native Interactions.
- `RegisterSpots` / `QuestPhase` 2.5 layout validation.
- Guard #2 (`attach-controller-lock`): installed hook reports 0 hits/timeouts in the latest boots;
  verify on a TWR-tab repro (`docs/MACWALL.md`).

## Documentation

| | Document | What it covers |
|---|---|---|
| 🧭 | [Porting playbook](docs/WINDOWS_TO_MACOS_PORTING.md) | Porting a Windows RED4ext plugin or framework to the Epic 2.5 arm64 build: recon, address model, Windows→macOS substitutions, the boot loop, pitfalls, checklist and cost model; § 0 is the porting philosophy (fix the layer you own, not the mod) with five case studies |
| 🛡️ | [MACWALL reference](docs/MACWALL.md) | MacWall Gateway (guards, `macwall.ini`, watchdog, broker, limits) and the MACWALL-TUI console (screens, keys, tiers, state files, developer commands) |
| 📜 | [Journey](docs/JOURNEY.md) | Engineering history of the Epic 2.5 port: the disproved premise, the crash → cause → fix record, the measured cost model, reproduction steps |
| 💡 | [Lessons](docs/LESSONS.md) | Distilled lessons: per-framework findings, the recurring bug-class catalog, verification methodology, a symptom → first-check table |
| 🔬 | [RE notes](docs/RE_NOTES.md) | Reverse-engineering notes on the two ink clone pairs (`InkWidgetLibrary_AsyncSpawnFromLocal`, `InkLayer_AttachWidgetTree`) and the corrected Epic rows |
| 📍 | [Anchors](docs/ANCHORS.md) | Generated table of the 354 verified Epic 2.5.0 anchors: name, hash, segment and offset |
| 🤝 | [Contributing](CONTRIBUTING.md) | Ways to help (mod reports, other game builds, ports), ground rules, checks before a pull request, what to include in a crash report |
| 🙏 | [Third-party notices](THIRD_PARTY_NOTICES.md) | Upstream projects and authors, per-mod credits, related projects surveyed, trademark notice |

<details>
<summary><b>Repository layout</b></summary>

```
macwall-modutils/
├── scripts/     install_epic, install_frameworks, build_bundle, detect_epic, verify, snapshot,
│                restore, boot_test, launch_epic_vanilla, build_modsettings, install_observer_plugin, install_recorder_plugin,
│                macwall (console launcher)
├── tools/       admission + rules (macwall_admit, macwall_reconcile, macwall_remove, macwall_rules,
│                manifest_status, tweak_lint), static checks (preflight, hook_preflight, table_lint,
│                plugin_loadcheck, plugin_triage, gen_tables), input merge (input_loader_mac),
│                boot verdicts (classify_boot, launch_check), Nexus tooling (nexus_index,
│                nexus_files, nexus_media, nexus_catalog), RE + anchor derivation (armxref, callgraph,
│                sig_scan, score_candidates, anchor_provenance, export_anchors, gen_mac_names),
│                game-folder history (macwall_state), session reports (run_report), SDK layout check
│                (layout_audit), settings presets and benchmarks (perf_bench, perf_monitor,
│                perf_passes), public manifest copy (manifest_public), …
├── data/        epic25_db.json + anchors.json (Epic 2.5 address data), compat_rules.json,
│                frameworks.json (installed framework versions), db_corrections.json,
│                hash_names.json, re_evidence.json, game_state.json (game-state history policy),
│                base/ (Steam 2.5 DBs used as references), backup/
├── porting/     macwall_gateway/ (guard plugin CMake project), macwall_observer/ (measures frames),
│                macwall_recorder/ (records crashes, freezes, silent damage), modsettings/ (macOS port overlay),
│                archivexl/ (macOS 2.5 port + tracked diff), hudpainter/ (preset; retired
│                importer fix in archive/), codeware/ (diff), cet/ (build notes + patch),
│                reddata/ + redfilesystem/ (dependency framework plugin ports), alwaysfirstequip/,
│                extraiconics/, immersivetimeskip/, virtualatelier/ (compat notes and the one shim)
├── config/      config.ini (red4ext), launch_epic_modded.sh, oracle/test launcher variants
├── docs/        engineering notes, porting playbook, philosophy, console and gateway reference,
│                assets/ (README banner and console screenshots)
├── tui/         MACWALL-TUI console: Rust + ratatui crate, binary `macwall-tui`
├── mods.yaml    per-mod manifest: zip, destinations, requires, inputs, scc, rules, excludes,
│                stage_files, pick (FOMOD option folders), in-game gates, notes
├── .github/     issue forms: mod report, other game build
├── CONTRIBUTING.md
├── THIRD_PARTY_NOTICES.md
└── LICENSE
```

Gitignored and local only: `upstream/` (third-party checkouts the builds need), `out/` (builds,
reports, snapshots, release bundles), `zips/` (your mod zips), `cache/` (Nexus cache), `logs/`,
`epic/`, `private/` (local full manifest and source snapshots), `tui/target/`, `.nexus.env`, and
game-derived binaries (`*.dylib`, `*.archive`, `*.xl`,
`*.redscripts`).

</details>

## Credits

The frameworks above were only possible to port because of these upstream projects; the exact
revisions are pinned in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md):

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

<details>
<summary><b>Related macOS projects</b> — other public Cyberpunk modding work on macOS, surveyed for reference</summary>

None of these targets the Epic Games Store build — every kit below is Steam- or GOG-locked, and
several explicitly refuse Epic builds, so macwall-modutils is currently the only public option for
the Epic build. Details, authors and what was read for comparison are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); no code from them is included here.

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

</details>

## License

This repository's own tools, documentation and address data are **MIT**-licensed — see
[LICENSE](LICENSE). Third-party components, upstream authors, port lineages and per-mod credits are
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

No third-party mod files are redistributed here. [mods.yaml](mods.yaml) is an install recipe — zip
name, destination mapping, framework requirements, compatibility rules and in-game gates — and the
mods themselves come from their authors. No game files are included either.

<p align="center"><sub>
Cyberpunk 2077 is a trademark of CD PROJEKT S.A. This project is unofficial, is not affiliated with
or endorsed by CD PROJEKT RED, and ships no game content.
</sub></p>
