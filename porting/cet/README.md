# CET (Cyber Engine Tweaks) for Epic 2.5 on macOS

Build notes for the macOS arm64 rebuild of CET plus the tracked clipboard patch.

## Source and version

- Upstream fork: `codeman101/CyberEngineTweaks`, branch `macos-upstream`, macOS CMake build
  under `macos/`.
- **Tag the source tree `v1.38.1`** before configuring: the CMake version check requires
  `^v?X.Y.Z` (a branch/branch-tag name fails it), and a placeholder `v1.0.0` makes mods pick the
  wrong behaviour — Immersive First Person selects its pre-1.14 `Observe` argument order and
  `requireCET("1.38.1")` fails. The final stack is CET **1.38.1** (see `data/frameworks.json`).
- Epic address work (see `docs/JOURNEY.md` § 4.7 and `docs/WINDOWS_TO_MACOS_PORTING.md`):
  `MacAddresses.hpp` `ScriptBinderLoad` `0x1113E44 → 0x1A484E4` (Epic skipped it, so
  `LuaVM::Initialize` never ran → `lua_checkstack(NULL)`; add the prologue/deferral guard),
  `MacVault.cpp` `g_pools` (35 rows), `OpcodeHandlers` `0x9A5C940 → 0x9A66A10`, `CStack_vtbl`,
  `ResourceDepot`, `CGameEngine` data rows, plus CET's 14 DB hashes in `data/epic25_db.json`.

## Build and install

Configure with CMake/Ninja (arm64, deployment target 15.5, the vendored `vendor-mac` deps, the
macOS RED4ext SDK, an exported-symbols list for the Lua entry points); the full configure
command is in `docs/WINDOWS_TO_MACOS_PORTING.md` § 4.

```bash
# after ANY configure (cmake <source-dir>), the generated SDK overlay has Steam rows again:
#   rewrite <build>/sdk-overlay/RED4ext/Relocation-inl.hpp with the Epic rows ("30 rows rewritten")
cmake --build <cet-build> -j 10
codesign --force --sign - <cet-build>/cyber_engine_tweaks.dylib
```

Skipping the overlay rewrite after a reconfigure produced 12 `Attach failed error=-2` and a SIGBUS
at 3 s; a plain `cmake --build` without reconfigure does not need it.

```bash
GAME="${GAME:-/Users/Shared/Epic Games/Cyberpunk2077}"
cp <cet-build>/cyber_engine_tweaks.dylib \
   "$GAME/red4ext/plugins/cyber_engine_tweaks/cyber_engine_tweaks.dylib"
codesign --force --sign - \
   "$GAME/red4ext/plugins/cyber_engine_tweaks/cyber_engine_tweaks.dylib"
```

Restart the game; after any rebuild, verify the log line `IFP logs CET=v1.38.1`.

## Clipboard / Cmd+V for the console (`clipboard.patch`)

The Metal ImGui backend never installed `GetClipboardTextFn` / `SetClipboardTextFn`, and
`ConfigMacOSXBehaviors` was never set. As a result `ImGui::InputText` (the console) could not
paste, cut, or copy: `Cmd+V` reached ImGui as a key but the clipboard was empty.

`clipboard.patch` adds NSPasteboard-backed callbacks and enables Cmd text-editing shortcuts in
`src/metal/MetalRenderer.mm`. Cmd+V now pastes into the CET console; Cmd+C/X/A work in text
fields.

Related overlay notes: the overlay key is backtick (`VK_OEM_3`); the shipped F11 value had been
corrupted by a 15-significant-digit JSON truncation.

## Audit follow-ups (2026-12-19)

- The installed CET source (`out/cet-src/macos/MacShims.cpp`, gitignored local tree) still has the
  2.3.1 `SharedTargetOwner` RVAs `0x37CE05C` / `0xFFFCB8` instead of Epic `0x3566714` /
  `0x4AE33D8`. CET currently attaches both targets directly through RED4ext because it loads before
  TweakXL/Codeware and the owner lookup returns null; the console log shows `INSTALLED`, not
  `DEFERRED`. Fixing the constants and doing a fresh CET configure (with the documented SDK-overlay
  rewrite) is an open follow-up; it only matters if plugin load order changes.
- `macos/MacEntry.cpp` `Query` still reports `1.38.0` while the source tag and the game's IFP log
  report `1.38.1`; the next CET rebuild should take the version from the CMake/tag value.
- Known documented gaps unchanged: `GameOptions`/`CPatches_OptionsInit` inactive on macOS,
  `Game.AddToInventory`, Oodle TweakDBID names, and `GetSingleton("PlayerSystem")` name mismatch
  (see `docs/LESSONS.md` §3.5).
