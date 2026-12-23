# Making Codeware + CET work on Epic Cyberpunk 2077 2.5 (macOS arm64)

*A full, honest account of a long debugging campaign: what was assumed, where it broke, how it was
deciphered, and why it took as long as it did.*

This document is the campaign retrospective. For the reusable procedure see
[`WINDOWS_TO_MACOS_PORTING.md`](WINDOWS_TO_MACOS_PORTING.md); for the distilled technical lessons
see [`LESSONS.md`](LESSONS.md); for the layering rationale see
§ 0 of [`WINDOWS_TO_MACOS_PORTING.md`](WINDOWS_TO_MACOS_PORTING.md).

*Figures in §2–§10 (anchor counts, plugin counts, boot counts) are campaign-time; the current
installed state is summarized in §11 and the README.*

---

## 1. TL;DR

Starting point: TweakXL + ArchiveXL worked on the Epic 2.5 build; the installed Codeware build
(1.20.3) predated the 2.5-compatible 1.21 line and was disabled; CET was not started; the project
believed Codeware needed **111 verified Epic addresses
in the RED4ext address DB** to pass a loader gate.

Ending point: **all four frameworks run on the Epic 2.5 build** — TweakXL 1.11.4, ArchiveXL
1.27.4, Codeware 1.21.2, and CET 1.38.0 (rebuilt as 1.38.1 before the stack settled) — with four plugins loaded, zero hook attach failures, and a
clean boot to the main menu. (The stack has since grown to eight frameworks — Mod Settings 0.2.30,
MacWall Gateway 1.5.1 and the two dependency framework plugins RedData 0.11.1 and RedFileSystem
0.16.1 joined it, and ArchiveXL 1.27.4 is now a tracked macOS port in `porting/archivexl/`; see
§11 and `docs/LESSONS.md` for the current state.)

The single most important discovery: **the standard Codeware never reads the RED4ext address DB.**
It carries its own hard-coded Steam-2.5 address tables (`MacRows`, the SDK `macOSAddressTable`,
PoolStorageProxy RVAs, and several constants). The "111 anchors" milestone was aimed at a gate
that only mattered cosmetically. The real work — for both Codeware and CET — was finding and
replacing **every embedded Steam RVA with its Epic equivalent**, and doing it across three
separate address spaces.

---

## 2. Where the campaign started — and what the first plan got wrong

The starting notes said:

- Working: NightCity 2.5 RED4ext loader 1.29.1, TweakXL 1.11.4, ArchiveXL 1.27.4.
- Codeware: the installed 1.20.3 predated the 2.5-compatible line and was disabled; a newer bundle (the standard
  v0.3.0 set) was staged outside the repo, and was believed to need 111 Epic anchors before
  the loader gate would accept it.
- DB: 225 verified / 827 entries, Epic Mach-O UUID `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`.

The implied plan was: derive 111 hash→offset anchors → mark them verified → the gate passes →
Codeware loads. The plan was executed and it was **wrong at the foundation**:

1. The staged `RED4ext_plugin_check` from the codeman101 v0.3.0 bundle printed:
   *"carries its own address table; the database check does not apply"* → `OK`.
   The **installed** NightCity 1.29.1 `red4ext_plugin_check` printed `REFUSE — 111
   unverified addresses`.
2. `nm`/`strings` on the staged standard `Codeware.dylib` showed **zero** occurrences of
   `RED4ext_ResolveAddress`, `cyberpunk2077_addresses.json`, or `RED4EXT_SDK_ADDRESS_DB`,
   but it *did* contain `Support::MacAddressResolver`, `MacRows()`, `Mac::Install*`, and
   exported `_codeware_mac_*` shims.
3. Reading the vendored loader source (`upstream/red4ext-codeman101`) confirmed the gate rule:
   `UnresolvedAmong` only counts **DB-present, unverified** hashes. A hash absent from the DB
   passes the gate but `Resolve()` returns 0. And `PluginRequirements::UsesLoaderAddresses` skips
   the DB check entirely for plugins that do not reference the loader's resolver.

**Consequence:** the standard Codeware resolves its own addresses. Marking the 111 DB entries
verified satisfies the *loader's* gate for the *installed* loader, but has no effect on what the
plugin actually calls. The plugin's real table — a 139-row `{u32 hash, u32 pad, u64 SteamRVA}`
array at file offset `0x3f7818` — computes `Red::MacGameBase() + SteamRVA`. On the Epic binary the
Steam RVAs point into the middle of unrelated code. That is why the standard build "loaded then
crashed".

This one misconception cost roughly the first third of the effort. It was only caught by (a)
reading the staged `plugin_check` note, (b) `nm`/`strings` on the dylib, and (c) reading the
loader's `PluginRequirements.cpp` / `Addresses.cpp`.

---

## 3. The methodology — the tools built

Rather than guessing offsets by hand, a small reverse-engineering toolkit was built. All of it is
in `tools/` and reproducible.

**Binary index (`tools/image_index.py`)**
Parses the 164 MB arm64 Mach-O with `numpy` into a SQLite DB: segments,
`LC_FUNCTION_STARTS` (433,700 functions), 260,170 strings, 73,388 `nm` symbols, chained fixups,
anchors. Build ~2 s; queries <1 s via a msgpack cache. Subcommands: `strings`, `callers`,
`callees`, `funcstart`, `findbytes`, `anchors`. This replaced re-parsing 164 MB per query (the
old tools took ~12 s each).

**RE-doc / evidence parser (`tools/re_docs.py`)**
Extracts 1,694 evidence entries from 34 upstream RE docs (`game25.md`, `port_2.5.0_*.md`,
`ADDRESS_AUDIT.md`, …): prologue byte strings, string anchors, Steam offsets, vtable slots,
registration-index notes.

**Codeware symbol spec (`tools/codeware_spec.py`)**
Parses all `nm -m | c++filt` symbols of the unstripped standard Codeware (1,188
`RawFunc`/`HookHandler` symbols) into hash → exact C++ signature → owning service, catching the
"function hook vs data global" split.

**Epic RTTI dump**
Booted with `RED4EXT_DUMP_RTTI=1`. The installed loader writes
`red4ext/logs/rtti_layout_macos.json`: `C2BDBD51`, **16,142 classes / 20,777 types**, with
`funcs`/`staticFuncs` as **name strings** (49,046 + 1,024). The Epic-2.5 and Steam-2.5 dumps are
**byte-for-byte identical in layout** (16,135/16,135 classes match; `funcs` registration order
identical) — i.e. store drift is code-only, not layout. (An earlier "18 gated classes differ" was
2.3.1→2.5 *version* drift, not store drift.)

**One-boot native-function oracle (`tools/oracle_rtti_walk.js`)**
The original ctor-hook oracle captured only 45 records (all loader/plugin self-test
registrations). It was replaced with a live RTTI walk: poll `CRTTISystem::Get()` (`1:0x19ea214`)
until non-null, enumerate classes via `GetClasses` (vtable +0x70), walk `funcs@0x48` /
`staticFuncs@0x58`, read `fullName@0x08`, `flags@0xA8`, `regIndex@0xF8/+0xF0`, and resolve the
handler through the disassembly-derived table `3:0x1cb2a10` (19,446 records, 12,172 distinct
names). CName hashes were resolved offline by FNV-1a64 over the RTTI name strings
(`tools/rtti_join.py`).

**Derivation engines**
Cluster-delta candidate generation, nearest-neighbour local deltas, exported-symbol candidates
(`red::memory::PoolStorageProxy<Pool>::*`), and string/prologue/callgraph fallbacks
(`tools/derive_remaining.py`, `derive_last4.py`, `derive_rows_remaining.py`). Every accepted
offset had to be an **exact `LC_FUNCTION_STARTS` entry with size ≥ 16** (or a documented
branch-thunk).

**Patch builders (`tools/build_codeware_epic.py`, `resolve_rows.py`)**
Patch the MacRows table and MOVZ/MOVK code sites, assert no Steam RVA remains, validate
round-trips, and **ad-hoc re-sign** the result.

**Boot harness + classifier (`scripts/boot_test.sh`, `tools/classify_boot.py`)**
A trap-restoring boot loop: install DB/config/dylib, boot the vanilla or modded blob with a
watchdog, then classify the newest loader log + the two-line-JSON `.ips`. PASS = `rc==143` ∧
`plugins ≥ 3` ∧ `attach failures == 0` ∧ no crash markers ∧ no fatal exception. This tight loop is
what made ~20 root-cause cycles tractable.

> Note on RTTI pairing: the `native_ptr` read from the handler table is a *handler slot*, not
> necessarily an `LC_FUNCTION_STARTS` entry; it was still useful (bridge hash→name→caller) but not
> a direct address oracle. It was kept as one signal among several.

---

## 4. Phase log — what was done, in order

### 4.1 Baseline & honesty
The working state was snapshotted. `verify.sh` was run. The installed old Codeware was `OK` per
the gate but ignored. The 111 gate hashes were derived (43 high / 8 medium / 60 low) and a
336-verified DB was briefly staged — then **reverted to the verified 225** because 60 were
low-confidence guesses and a verified-but-wrong anchor is worse than an unverified one. (This
instinct proved correct later: those guesses produced crashes.)

### 4.2 The pivot (Section 2) and the first empirical test
The standard Codeware was installed with the 336 DB and `ignored = []`. It logged
`Codeware 1.21.2 is initializing…` and then died. That was the first real signal that the plugin
uses its own table.

### 4.3 Code signing — the hidden first crash
The `.ips` said `EXC_BAD_ACCESS / SIGKILL (Code Signature Invalid)`, `termination: CODESIGNING /
Invalid Page`, fault in `MacRows() → memcpy`. Patching the `__TEXT` pages of an ad-hoc-signed
dylib invalidates its CodeDirectory, and the kernel kills the process when a modified page is
faulted in. **Fix: `codesign --force --sign -`** after every patch. (Now baked into every build
tool.)

### 4.4 Rejecting the "trap stub" shortcut
After re-signing, Codeware initialized but 7 hooks failed (`patch=far error=-2/-3`). The tempting
shortcut was to point unresolved hooks at the never-called twin `1:0x4aee2c0` (precedent: one
InkSpawner stub). It was established that the 8 "Mac-only" hashes were *real* `OrThrow` hooks
that **fire on Steam**, that `plugins2.md`'s "NOT FOUND" referred to *Windows-only* hooks, and
that real Epic equivalents exist. So the trap stub would have silently disabled 8 working
features. It was refused, and real addresses were derived instead.

### 4.5 Source rebuild — the real path
`codeman101/cp2077-codeware` (branch `mac-v1-1.21`) and `codeman101/RED4ext.SDK-macos` (the branch
is `mac-next-sdk1212`, **not** `…-up`) were fetched, `upstream/vendor-mac` was populated
(luajit2, imgui, sol2, nlohmann/json, hopscotch-map, stb, TiltedCore), and `brew install freetype
libpng` was run. The macOS plugin build **succeeded on the first try** (`macos/CMakeLists.txt`,
66/66), producing a clean 5.19 MB `Codeware.dylib`. This opened the clean path: regenerate the
source's address tables with Epic RVAs and rebuild, instead of binary-patching a signed artifact.

### 4.6 The loader gate is real, but satisfiable
The **installed NightCity 1.29.1 loader always applies the DB gate** (it lacks the "carries its
own table" skip). With the verified 225 DB it refused Codeware. `RED4EXT_ALLOW_UNVERIFIED_ADDRESSES=1`
dropped the refusal from 111 to **23** — exactly the DB entries with an explicit **zero offset**.
Giving those non-zero, verified offsets made the gate pass. The DB grew carefully to 336 → 337 →
351 verified as more anchors were resolved, and `verify.sh` stayed green throughout.

### 4.7 The debugging ladder (each row is one boot cycle)

| # | Symptom | Root cause | Fix |
|---|---|---|---|
| 1 | `SIGKILL (Code Signature Invalid)` in `MacRows` | patched signed `__TEXT` | ad-hoc re-sign |
| 2 | 7 hooks `patch=far -2/-3`, then SIGBUS at `0x10b3cac` | targets mid-function / 4-byte stubs (`0x44ab610`) | snap to exact starts with size≥16 |
| 3 | SIGBUS at `0x10b3cac`, stack `CRTTISystem_Get` | SDK `macOSAddressTable` (Steam) not patched | rewrite whole SDK table to Epic; `CRTTISystem_Get = 0x19EA214` (a near-miss: it is *not* the containing fn `0x10B3B18`) |
| 4 | `Memory_PoolStorage_OOM`, `memmove(dest=0x8)` | `MacSupport.cpp` `g_pools` (20 PoolStorageProxy RVAs) were Steam → dlsym mismatch → alloc null | 20 Epic RVAs |
| 5 | SIGSEGV in RTTI init (`0x19f2430`), `ldr x9,[x8+0x88]` | `Handle_ctor` (hash 3121353053) → `0x19CDE68`, not a ctor | real ctor `0x195E724` + full audit of 59 Steam literals (44 fixed, 15 comments, 0 missing) |
| 6 | **Codeware PASSES** (3 plugins, vanilla blob) | — | production boot PASS |
| 7 | Modded-cache crash in `TweakDB` (`vtable+0xC8 = 0`) | `ISerializable_sub_C0` (hash `2149588021`) TrapStub → 0; cache had Codeware **1.20.3** scripts | map to `1:0x19e70ac`; install 1.21.2 scripts; recompile with `scc` |
| 8 | **Modded PASS** (3 plugins) | — | — |
| 9 | CET build: CMake `FATAL_ERROR` on version | tag `macos-arm64-pr1068-…` fails `^v?X.Y.Z` | add local tag `v1.0.0` |
| 10 | CET gate `REFUSE — 14 unverified` | CET uses the DB resolver | add its 14 hashes (DB → 351) |
| 11 | CET menu renders, then `lua_checkstack(NULL)` | `MacAddresses.hpp` `ScriptBinderLoad` still Steam `0x1113E44`; Epic skipped it → `LuaVM::Initialize` never ran | `0x1A484E4` + deferral guard |
| 12 | `[cet] [vault] MISMATCH` × pools, hash `3578730042` trap stub | CET's `MacVault.cpp` `g_pools` (35 Steam rows) | 35 Epic RVAs; OOM → `0x240DC` |
| 13 | `blr` null in script VM, `x12=0x39532858` (OpcodeHandlers) | CET's baked `OpcodeHandlers = 0x9A5C940` (BSS, zero) | Epic `0x9A66A10`; + `CStack_vtbl`, `ResourceDepot`, `CGameEngine` data rows |
| 14 | **ALL FOUR PASS** (`rc=143`, 4 plugins, 0 attach failures, no crash) | — | final production boot + snapshot |

The ladder is the story: **every failure was a Steam RVA left in place, in one of several
different tables.** Each surfaced only at runtime, each required a fresh boot, and each fix was
small once the frame was symbolized.

---

## 5. Why it took as long as it did

1. **The plan targeted the wrong problem.** The task was framed as "derive 111 DB anchors." The
   real task was replacing the Steam RVAs embedded inside the plugins. Time spent on DB anchors was not wasted
   (the loader gate does need them), but it was aimed at a gate whose premise — that Codeware
   reads the DB — was false. Discovering that required reading the loader source and the dylib
   symbols, not just following the plan.

2. **Three independent address spaces, each with its own mechanism.** The RED4ext DB
   (`seg:offset`, verified-gated), Codeware's `MacRows`/SDK table/`g_pools`
   (`MacGameBase + SteamRVA`, unverified), and CET's overlay/`MacVault`/SDK rows. Fixing one does
   nothing for the others; each had to be enumerated and rewritten separately.

3. **Everything failed only at runtime, and each run costs a boot.** A 60–100 s boot plus
   log/`.ips` analysis per hypothesis; ~14 distinct crash→cause→fix cycles. There is no static
   signal that says "this table entry is a Steam RVA used on the init path" — you find out by
   running.

4. **No Steam binary to diff against.** The project constraint was Epic only, so there was no
   Steam side to disassemble at the failing offset. Every Epic address had to be derived
   statically (cluster deltas, callgraph, strings, vtable slots, source reading) and then
   validated to be an *exact* function start — and "exact start" ≠ "right function" (the trap
   with `0x10B3B18` vs `0x19EA214`).

5. **Near-misses are expensive.** Several fixes looked plausible but were subtly wrong (snapping
   a Steam RVA to its *containing* Epic function; reusing a low-confidence anchor). Each
   near-miss cost another boot and, in some cases, a code-signature relaunch.

6. **Build-system yak-shaving.** CET needed the right branch name, a version tag, 7 vendored
   deps, Homebrew static libs, and a post-configure overlay patcher. That is real time that
   produces no plugin behavior until the very end.

7. **Operational overhead.** A few helper runs returned empty and had to be retried; the repo DB
   was twice rebuilt but not copied to the live game (two extra boots).

Nothing here was conceptually hard — **the difficulty was breadth and runtime-only feedback.**
The methodology (fast boot loop + symbolized frames + "all Steam RVAs are suspect") is what made
the back half tractable.

---

## 6. What "working" meant at the end of this campaign

Verified by boot to the main menu/watchdog, modded script cache, 70 s window:

- `4 plugin(s) loaded`: TweakXL 1.11.4, **Cyber Engine Tweaks 1.38.0**, ArchiveXL 1.27.4,
  **Codeware 1.21.2**.
- `attach failures == 0`; no `SIGBUS/SIGTRAP/SIGSEGV`, no assert, no fatal exception.
- CET: all 15 hooks `INSTALLED`, engine window + input monitor found.
- Codeware: initialized, RTTI post-register, `codeware_postLoadScripts called`, services
  (`CustomPopupManager`, `ButtonHintsManager`, `ScriptableEnv`) loaded.
- DB: 828 entries, **351 verified** (campaign-time; current: 831 entries, 354 verified — §11); `verify.sh` reports `OK` for all plugins.

Not done at that point: an in-game play-through with a specific mod triggered. The boot path and
script execution were verified; the final "does this mod do its thing in-game" confirmation is a
manual step (recorded per mod in `mods.yaml`).

---

## 7. Final installed state of this campaign

- Redistributable-free, local-only artifacts (dylibs are gitignored, not committed):
  - source-rebuilt Codeware 1.21.2 (Epic RVAs).
  - source-rebuilt CET 1.38.0 (Epic RVAs).
  - `data/epic25_db.json` — 351 verified Epic anchors at campaign end (current: 354 of 831 — §11).
- Game install (`/Users/Shared/Epic Games/Cyberpunk2077`):
  - `red4ext/bin/x64/cyberpunk2077_addresses.json` = the 351 DB.
  - `red4ext/plugins/Codeware/Codeware.dylib` = the rebuilt Codeware.
  - `red4ext/plugins/cyber_engine_tweaks/` = the rebuilt CET + fonts/scripts/mods.
  - `red4ext/config.ini` `ignored = []`, `core_hooks = ["CGameApplication_AddState"]`.
  - Modded cache at `r6/cache/modded/final.redscripts` (Codeware 1.21.2 scripts).
- Launch: `<game>/launch_epic_modded.sh` (vanilla cache untouched; `-scriptsBlobPath`).
- Snapshots: local snapshot tarballs written by `scripts/snapshot.sh`.
- Backups of the pre-change state: the game tree's `_modkit_backup/` directory.

---

## 8. Reproduction (short)

```bash
# Epic addresses/tables
python3 tools/image_index.py build
python3 tools/resolve_rows.py           # 138/139 MacRows + 8/8 RVA sites
python3 tools/build_codeware_epic.py    # patch + re-sign -> Codeware.dylib

# Codeware from source (Epic RVAs)
#   upstream/codeware-codeman101 (branch mac-v1-1.21),
#   upstream/RED4ext.SDK-macos, upstream/vendor-mac populated,
#   brew install freetype libpng
cmake -S <codeware-src>/macos -B build/codeware -G Ninja \
      -DCMAKE_BUILD_TYPE=Release -DRED4EXT_SDK_DIR="$PWD/upstream/RED4ext.SDK-macos" \
      -DCODEWARE_DIR="$PWD/<codeware-src>" \
      -DCMAKE_OSX_DEPLOYMENT_TARGET=15.5
cmake --build build/codeware -j 10
codesign --force --sign - build/codeware/Codeware.dylib

# CET from source (Epic RVAs + MacVault/MacAddresses/OpcodeHandlers fixes + overlay rewrite)
#   see docs/WINDOWS_TO_MACOS_PORTING.md § 4 for the configure command and the overlay step

# Verify + boot
GAME="${GAME:-/Users/Shared/Epic Games/Cyberpunk2077}"
scripts/verify.sh "$GAME"
scripts/boot_test.sh --tag check --db data/epic25_db.json \
    --dylib build/codeware/Codeware.dylib --ignored '[]' --watchdog 70
```

The current, fuller procedure (including the overlay rewrite and the Mod Settings build) is in
[`WINDOWS_TO_MACOS_PORTING.md`](WINDOWS_TO_MACOS_PORTING.md).

---

## 9. Transferable lessons

1. **Verify the premise before optimizing it.** "Derive 111 anchors" was a plan for a problem
   that wasn't the real one. Read the loader source and the plugin's symbols *before* building a
   pipeline.
2. **Runtime is the only oracle; make the loop cheap.** The classifier + trap-restore harness paid
   for itself many times over.
3. **Symbolize every crash frame immediately.** Each time the PC/LR was mapped to a named
   function, the root cause followed quickly (`memmove`, `lua_checkstack`, `Handle_ctor`,
   `OpcodeHandlers`).
4. **Treat "hard-coded Steam RVA in a table" as suspect #1.** Enumerate *all* tables: MacRows,
   SDK `macOSAddressTable`, `g_pools`, CET vault, overlay rows, and named constants. There is
   always one more.
5. **Re-sign after any byte patch.** The code-signature kill is silent at first and looks like a
   logic bug.
6. **"Exact function start" ≠ "correct function."** Snapping a mid-function RVA to its containing
   start is a trap; verify the identity (prologue, callers, vtable slot, or a verified anchor).
7. **Don't accept a bandaid.** The trap-stub shortcut would have "worked" (survived) while
   silently disabling 8 real hooks. Refusing it forced the correct derivation.
8. **Keep the working state and restore every boot.** The trap-restore harness meant ~20 risky
   experiments never damaged the install.

---

## 10. Cost model

This campaign ran **entirely on-device, single machine, no cloud**. Below is the measured
footprint, followed by an honest assessment of where the time went.

### 10.1 Disk (measured)

| Item | Size |
|---|---|
| Whole repo incl. local build trees/artifacts, `upstream/`, `.git` | **1.8 GB** |
| `upstream/` (vendored sources + fetched deps) | 466 MB |
| `data/` (address DBs) | 2.9 MB |
| `tools/` | 860 KB |
| Binary index (SQLite) | 52 MB |
| Word/function cache (msgpack) | 123 MB |
| Epic RTTI dump | 8.1 MB |
| Live native RTTI walk (JSONL) | 3.0 MB |
| Codeware build trees (× 3) | 72 + 61 + 259 MB |
| CET build trees (× 4) | ~109 MB each (~435 MB) |
| Snapshots | 65 MB total (~11 MB each) |
| Game-side backup dirs (`_modkit_backup`) | 2.9 MB |
| Input game binary | 164,378,016 B (164 MB) |
| Produced dylibs | Codeware 5,156,784 B · CET 10,943,664 B |
| Network fetched once (Codeware + SDK + CET deps + brew libs) | ~229 MB |

**Total disk touched by the whole campaign ≈ 1.8 GB** (repo) + 65 MB (snapshots) + 2.9 MB (game
backups). The multiple CET/Codeware build trees are the bulk and could be pruned; they were kept
for reproducibility.

### 10.2 CPU / memory / time (measured where possible, estimated otherwise)

| Dimension | Observed | Notes |
|---|---|---|
| Binary index build | **~2 s** (one process) | vectorized `numpy` over 164 MB |
| Index query latency | **0.49 s** measured (`funcstart`) | mmap + msgpack cache; was ~12 s before the index |
| `scc` script-cache compile | seconds–tens of seconds | 18.9 MB blob out |
| `cmake --build -j10` (Codeware / CET) | minutes | 66–81 targets, static LuaJIT/imgui |
| Peak RAM per tool process | **~1 GB estimate** | 164 MB image + ~164 MB `uint32` array + SQLite; well-bounded |
| RAM across `-j10` builds | **a few GB estimate** | never approached machine memory |
| Game boots | **~25–30 launches**, each resident in the watchdog window | ~23 logged boot runs + oracle logs + inline runs |
| Hard crashes captured | **19 `.ips`** in one capture day (+ loader `_exit` crashes without `.ips`) | ~20–25 total |
| Distinct crash→cause→fix cycles | **14** (Appendix A) | ~1 boot each |
| Wall-clock of this campaign | **≈14.5 h** (snapshot timestamps) | boot-and-analyse time |

> Honesty note: build timings, boot counts and crash counts are measured from artifacts; **peak
> RSS for the index and builds is estimated**, not instrumented — the working set is small and
> bounded, but exact RSS was not recorded.

### 10.3 Where the time went

**Compute was never the bottleneck.** The heaviest single operation was a `cmake -j10` build of a
5–11 MB dylib (minutes). The index build is 2 s; queries are sub-second. The CPU cores idled most
of the campaign. The largest resident set is the 164 MB game binary plus a ~164 MB NumPy array
and SQLite pages — order **~1 GB**. Disk pressure was negligible.

The wall-clock cost was dominated by the *feedback loop*, not FLOPs:

1. **Boots are serial and slow.** You cannot run two game instances against the same
   install/window; each hypothesis costs a 60–100 s boot plus log/`.ips` analysis. ~25–30 boots
   ≈ **30–50 min of pure game runtime**, plus the reasoning between them.
2. **The bottleneck was hypothesis count, not CPU.** A "Steam RVA left in a table" only reveals
   itself at runtime; each of 14 distinct failures required its own boot. More cores would not
   reduce boot latency.
3. **Breadth of tables.** Three independent address spaces (RED4ext DB, Codeware
   MacRows/SDK/`g_pools`, CET overlay/vault/SDK) meant many separate `Steam→Epic` rewrites, each
   needing its own validation boot.

**What did materially help** (and is the transferable lesson for compute budget):

- The **SQLite index + msgpack cache**: ~12 s → **0.5 s** per query, repeated hundreds of times.
  This is the single biggest compute win.
- The **trap-restore boot harness + classifier**: turned each boot into a cheap, safe,
  machine-readable experiment (PASS/FAIL + symbolized crash), so ~25 experiments never risked the
  working install.
- **Parallel static work** (derivations, fetches, builds) while boots ran.

**Net:** the limit was the sequential boot-and-analyze loop and the reasoning per hypothesis. If
this were to be automated, the win would come from **shorter boots** (synthetic harness/skip-to-
state) and **better static pre-filtering of Steam RVAs**, not from a bigger machine.

### 10.4 Reproduction of these measurements

```bash
sysctl -n machdep.cpu.brand_string hw.ncpu hw.memsize
du -sh upstream data tools
/usr/bin/time -p python3 tools/image_index.py funcstart 1:0x19d07bc
```

---

## Appendix A — Crash → cause → fix (condensed)

```
SIGKILL (Code Signature Invalid)      patched signed dylib           codesign --force --sign -
patch=far -2/-3 + SIGBUS 0x10b3cac    mid-function/stub targets      exact starts, size>=16
SIGBUS CRTTISystem_Get                SDK macOSAddressTable (Steam)  rewrite to Epic; 0x19EA214
Memory_PoolStorage_OOM memmove 0x8    MacSupport g_pools (20)        Epic PoolStorageProxy RVAs
SIGSEGV ldr [x8+0x88]                 Handle_ctor -> 0x19CDE68       real ctor 0x195E724
modded SIGSEGV vtable+0xC8            ISerializable_sub_C0 TrapStub  -> 1:0x19e70ac + 1.21.2 scripts
CET lua_checkstack(NULL)              ScriptBinderLoad 0x1113E44     -> 0x1A484E4 (+ defer)
[cet][vault] MISMATCH                 CET MacVault g_pools (35)      Epic RVAs; OOM -> 0x240DC
CET blr NULL x12=OpcodeHandlers hash  0x9A5C940 (BSS)                -> 0x9A66A10 + 3 data rows
```

## Appendix B — Tool inventory (new in this effort)

```
tools/image_index.py          SQLite index of the 164 MB binary (numpy/msgpack/capstone)
tools/codeware_spec.py        unstripped Codeware RawFunc/HookHandler spec
tools/re_docs.py              parse upstream RE docs into evidence
tools/oracle_resolver.js      Frida hook of RED4ext_ResolveAddress
tools/oracle_ctors.js         Frida ctor-hook oracle (raw CName hashes)
tools/oracle_rtti_walk.js     live RTTI walk -> JSONL
tools/rtti_join.py            FNV-1a64 name<->CName join
tools/derive_remaining.py     cluster-delta / nearest-neighbour derivation
tools/derive_last4.py         final-4 derivation (callgraph/strings/vtables)
tools/derive_rows_remaining.py  remaining-rows derivation
tools/resolve_rows.py         authoritative rows resolver (MacRows + RVA sites)
tools/build_codeware_epic.py  patch MacRows + MOVZ/MOVK + re-sign
tools/patch_codeware_macrows.py / _rvas.py / _gameinstance.py   (earlier patch steps)
tools/apply_proposals.py      merge candidates into anchors.json
tools/apply_codeware_anchors.py  merge Codeware rows into anchors.json + DB
tools/audit_steam_rva.py      sweep for remaining Steam RVAs
scripts/boot_test.sh          trap-restoring boot harness
tools/classify_boot.py        log + .ips classifier (PASS criteria)
scripts/detect_epic.sh / install_epic.sh / launch_epic_vanilla.sh
config/launch_epic_oracle.sh / launch_epic_rtti_oracle.sh
```

## Appendix C — Key Epic offsets that unblocked things

```
CRTTISystem_Get            1:0x19ea214   (NOT 0x10b3b18 / 0x10b3cac)
CClass::CreateInstance     1:0x19f9a10   (hash 1518341917)
Handle_ctor                1:0x195e724   (hash 3121353053)
OpcodeHandlers             3:0x1d32a10   (hash 961751128; 0x9A66A10 as __TEXT-relative)
CBaseFunction_Handlers     3:0x1cb2a10   (disassembly-derived from ExecuteNative)
ISerializable_sub_C0       1:0x19e70ac   (hash 2149588021 and 3689484881)
Memory_Vault* (PoolStorage) 1:0xf36xxx (PoolStorageProxy dlsym RVAs)
Memory_PoolStorage_OOM     1:0x240dc     (hash 3578730042)
Codeware resource cluster  1:0x1b3c9c8 / 0x1b3cc70 / 0x1b3ca40 / 0x1b3e984
InkSpawner_FinishAsyncSpawn 1:0x4d10f70  (real function; replaces TEMP 0x4aee2c0)
PlayerSystem_OnPlayerSpawned 1:0x4ae33d8
IndexHandler_ScriptBinderLoad 1:0x1a484e4 (CET; prologue a90367fa...)
```

## Appendix D — Input Loader (macOS, plugin-less)

Upstream Input Loader is a Windows RED4ext plugin (`input_loader.dll`, PE32+ x86-64) and cannot
run on macOS. What it actually does was checked instead of assumed:

- The **engine binary** already contains the config keys it relies on — `Player/Input`,
  `InputContextFile`, `InputMappingFile`, `inputUserMappings`, `inputContexts` — so the engine can
  consume the ini without any plugin.
- The **DLL** contains `r6/input`, `r6/cache`, `input_loader.ini`, `CreateFileW`, `WriteFile`,
  and **no** `MinHook`/`Detours`/hook code. It is a *file producer* (merge + write), not a runtime
  hook.

So the port is `tools/input_loader_mac.py`: merge `r6/input/*.xml` into the vanilla `r6/config`
inputs, write `r6/cache/inputContexts.xml` + `inputUserMappings.xml`, and write
`engine/config/platform/mac/input_loader.ini` (upstream targets `pc/`). The shipped package's
`r6/cache/*.xml` were byte-identical to vanilla, which validated the mechanism safely. The only
feature that genuinely needs the DLL is the dynamic `InputLoader::Add` C++ API for other plugin
dylibs; static `r6/input/*.xml` mods work without it.

## 11. After the Codeware/CET campaign: current state (2026-12-19)

The campaign ended with four plugin frameworks and 351 verified anchors. The installed stack now
has RED4ext 1.29.1 plus eight framework plugins with 0 attach failures and 831 entries / 354
verified anchors: TweakXL 1.11.4, ArchiveXL 1.27.4 (`porting/archivexl/`), Codeware 1.21.2, CET
1.38.1, Mod Settings 0.2.30, MacWall Gateway 1.5.1, RedData 0.11.1 and RedFileSystem 0.16.1
(`data/frameworks.json` unchanged).

- **ArchiveXL macOS port (`porting/archivexl/`, tracked diff `archivexl-epic25-mac.diff`)** — 2.5
  `.xl` archive scope (`ArchiveScope` Mod = 6), 2.5 `worldStreamingSector`/`worldCompiledSector`
  layout with RTTI-validated `PatchSector` and the `StreamingSector_PostLoad` hook at
  `1:0x4aaa3d0` (DB correction 3972601611). Streaming-block merging is **ON by default**
  (`ARCHIVEXL_MAC_NO_STREAMING_BLOCKS=1` opts out); the block-merge write matches 2.5 RTTI and
  restores the world content of 14 block mods (Weeee slide, Dark Future worldbuilder, Deceptious
  mods…). The macOS log writer now flushes INFO/DEBUG lines.

  **The save-load crash was a dummy-node swap, not RegisterSpots and not streaming blocks.** The
  port's node deletion swapped a dummy `worldStaticMeshNode` into the setup of a cooked mesh node
  (`Weeee #1390 test_glass_megabuilding`, innerNodeIndex 495); the cooked-mesh instance read the
  dummy's `meshAppearance` CName ("default", FNV1a64 `0xebada5168620c5fe`) as a pointer →
  SIGSEGV at `Cyberpunk2077+0x49d03bc`. It recurred with `RegisterSpots` off, and streaming
  blocks were never the cause. Fix: never swap nodes for cooked/instanced types; `HideNodeSetup`
  (setup scale 0, Z −2000), `HideCookedMeshInnerNode` (clears the inner record's mesh path),
  `HideInstancedMeshInnerNode` (zeroes the per-instance RenderProxyTransform scales via
  transformRanges). Weeee's wall and glass are hidden; confirmed in game.

  **Equipment-EX wardrobe freeze** — same-thread self-deadlock: the game write-locks the owner's
  `gameAttachmentSlots` byte lock (+0x100) and, while holding it, calls GetSuffixes; ArchiveXL's
  inner-sleeves check (`IsVisualTagActive` → `FindSlotData`) waited on that lock forever. Only
  inner-torso families with the inner-sleeves suffix froze. Fix: `SlotsReadGuard` try-acquires a
  reader without waiting; if write-locked, skip the check and keep the game's suffix (`[axl]
  visual-tag check skipped`). Confirmed in game.

  Still fail-closed OFF (unverified 2.5 layouts; installed consumers: Dark Future and They Will
  Remember, whose 30 quest entries are not loaded, effect in play not confirmed): `QuestPhase`
  (`ARCHIVEXL_MAC_QUESTPHASE=1`) and `AIWorkspotManager::RegisterSpots`
  (`ARCHIVEXL_MAC_SPOTS_HOOK=1`). Bisect gates: `ARCHIVEXL_MAC_NO_EXTENSIONS`,
  `ARCHIVEXL_MAC_NO_SECTOR_HOOK`.

- **HUD Painter (`porting/hudpainter/`)** — runs with no repo-owned script: its zip is untouched
  and it relies on the framework/port fixes (Codeware names + state persistence, RedData,
  RedFileSystem). An importer fix (`zz_HudPainterImporters.reds` + `importers.json`, 97 styles)
  was built 2026-12-19 on the engine behaviour that importing styles copy resolved `MainColors.*`
  values at compile (`0x104cf9084`) and never refresh them. An A/B test on 2026-12-20 with the
  `FROST WHITE PURPLE` preset active measured 31 points across main menu, HUD in world and hub
  inventory: hub 13 of 15 identical and 2 off by 1 RGB unit, main menu 4 of 5 identical (the
  fifth differed only by a controller button glyph in B), HUD the same colours with small
  brightness shifts from the scene behind the translucent HUD — so the fix changed nothing
  visible at boot. It was retired 2026-12-20: removed from the game (`r6/scripts/HUDPainter/`),
  the script cache recompiled without it, and both files moved to `porting/hudpainter/archive/`.
  The engine finding stays: a preset change through HUD Painter's Apply reaches importing styles
  only after a restart (the next launch applies the active preset fully at boot). New
  user-confirmed preset `FROST WHITE PURPLE.json` (in `porting/hudpainter/` and
  `r6/storages/HUDPainter/`): Icy Frost with blue/cyan → soft lavender-white, Active*/accent
  keys → purple. Unpaintable by design: literal-colour
  `buttons_pause_menu.inkstyle`/`common_button.inkstyle`; `base_buttons.inkwidget`'s keyboard
  indicator binds nonexistent `MainColors.MindBlue`.

- **Manifest and release** — 61 entries: 58 installed = 56 mods + 2 dependency framework plugins
  (0 staged, 3 deferred: `in_world_navigation`, `native_interactions`, `realistic_map_4k`); the
  TUI hides the 2 frameworks and presents 59 mods (56 installed + 3 deferred). Of the 56 installed
  mods, 50 run with their own files untouched (18 no fixes, 26 framework/port fixes, 6
  installer-side handling only); 6 are changed: `always_first_equip`, `extra_iconics`,
  `immersive_timeskip`, `immersive_first_person`, `immersive_third_person` and
  `inventory_adjustments_hub` (reasons in README). The current release bundle
  `out/macwall-frameworks-epic25-v0.2.1.zip` (built 2026-12-23; RED4ext 1.29.1 with the Epic
  address database plus the eight frameworks, each licence next to its binary) supersedes v0.2.0, whose
  ArchiveXL made a male V bald (`porting/archivexl/README.md`).

- **Open items** — CET `SharedTargetOwner` 2.3.1 RVAs and `Query` reporting 1.38.0; dense-crowd lag
  case; In-World Navigation arm64 DLL port; framework-bump campaign (TweakXL 1.12.x / ArchiveXL
  1.28.x / Codeware 1.21.4) unlocking Cyberware-EX 1.7.0, Equipment-EX 1.3.1 and Native
  Interactions; `RegisterSpots`/`QuestPhase` 2.5 layout validation; guard #2
  (`attach-controller-lock`) attach path unverified in the latest boots (0 hits/timeouts) — verify
  on a TWR-tab repro (`docs/MACWALL.md`).


---

*This document records a single, long debugging campaign. The code and data are the artifact;
this is the reasoning trail, so the next port does not repeat it.*
