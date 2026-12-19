# Mod Settings (`jackhumbert/mod_settings` v0.2.30) → macOS arm64, Epic 2.5

A native RED4ext plugin that adds an in-game settings menu for other mods' config variables.
Upstream is Windows-only (`mod_settings.dll` is PE32+ x86-64; `packed.reds` declares native
classes/functions implemented only by that DLL). The tracked macOS port lives in this directory:

| path | what it is |
|---|---|
| `macos/` | macOS CMake build (`CMakeLists.txt`), generated SDK table (`MacSdkRows.inc`, `MacSdkRows.spec.inc`, `MacSdkExtras.json`), pool list (`MacPools.inc`), `MacVault.cpp`, reconstructed headers under `macos/include/` |
| `src/` | the plugin sources with macOS changes (`ModSettings.cpp`, `Main.cpp`, `Utils.cpp`, `RuntimeVariable.*`, `IRuntimeVariable.cpp`, `Variable.*`, `MacTrace.hpp`, `MacTypeFromString.hpp`, `ActionNameEx.*`, `ModConfigVar.hpp`, `Scripting/RTTIRegistrar.*`, `Hooks/ApplyOverrides.*`, `Hooks/CScriptedDataEnvironment_dtor.cpp`) |
| `include/` | public `ModSettings/ModSettings.hpp` (`AddVariable`) |
| `deps/red_lib/` | the portability-patched RedLib headers |
| `redscript/` | tracked `.reds` overlay: `ModSettings.reds` (adds the pad-capture natives), `Module.reds` (the module declaration mods gate on), `SelectorControllers/*` |
| `hashes.json` | every live hash, its Epic offset, evidence method and confidence |

Build with `scripts/build_modsettings.sh [work-src-dir] [build-dir]`: it reconstructs an upstream
tree from `upstream/mod_settings-src`, overlays `macos/`, `src/`, `deps/` and `include/`, builds
with CMake/Ninja, ad-hoc signs the `mod_settings.dylib`, and runs
`tools/plugin_loadcheck.py --dylib` (the authoritative static link gate). Requirements: the macOS
RED4ext SDK at `upstream/RED4ext.SDK-macos`, an upstream `mod_settings` checkout, CMake/Ninja and
Apple clang (C++20, arm64, deployment target 15.5, `-undefined dynamic_lookup`). The resulting
plugin exports `Main`, `Query`, `Supports` (RED4EXT v1 plugin entry points), `AddVariable`, and
`modsettings_process_script_data(void*)` (consumed by MacWall Gateway, below).

## Windows → macOS substitutions

| Windows | macOS replacement |
|---|---|
| `<Windows.h>`, `<TlHelp32.h>` (`stdafx.hpp`, `Main.cpp`) | removed; SDK `Common.hpp` → `WinCompat.hpp` on non-Windows |
| `BOOL WINAPI DllMain(...)` | kept behind `_WIN32`; on macOS a `__attribute__((constructor))` attach calls the same singleton getter |
| `GetModuleFileNameW(aHandle, pluginPath, MAX_PATH)` | `Utils::GetPluginDir()`: `dladdr` on a local anchor → dylib directory (the RED4ext handle is not a Mach-O image) |
| `GetModuleHandle(nullptr)` for the base-address log | SDK `WinCompat.hpp` maps it to `_dyld_get_image_header(0)` |
| `Utils::GetRootDir()` (`bin/x64/exe` + 3 parents) | `<plugin dir>/../../..` (the plugin lives at `<game root>/red4ext/plugins/mod_settings`); fallback `_NSGetExecutablePath` |
| `%ls` with `std::filesystem::path::c_str()` | `%s` with `path.string().c_str()` (macOS path value type is `char`) |
| `__declspec(dllexport/dllimport)` in `ModSettings/ModSettings.hpp` | `__attribute__((visibility("default")))` / empty |
| `_wfopen(configPath.c_str(), L"r")` | `std::fopen(configPath.string().c_str(), "r")` |
| `GetCurrentThreadId()` | `std::hash<std::thread::id>{}(std::this_thread::get_id())` |
| `__fastcall` on virtual overrides | empty macro (`-D__fastcall=`) |
| `UniRelocFunc` / `RTTITYPE(hash)` | local shims over `RED4ext::UniversalRelocFunc` / `UniversalRelocPtr` |
| Hook member-function pointers | `UniRelocFunc<R (*)(Class*, Args...)>` (casting to a member-function pointer is illegal in the SDK) |
| `ExecuteFunction(instance, func, nullptr, a, b)` | build a `RED4ext::StackArgs_t` and call the non-variadic overload |
| `CClass::CreateInstance<T>()` | `reinterpret_cast<T*>(configVarType->CreateInstance())` (the macOS SDK returns `void*`) |
| `DynArray.size` / `.entries[i]` | `.Size()` / `operator[]` (macOS SDK `DynArray` is private + STL-like) |
| `ink::ActionName::name` | macOS generated header keeps `0x40` opaque; `ToName()` reads the `CName` at `+0x40` |
| `std::find` over `WeakHandle<ISerializable>` vs `WeakHandle<IScriptable>` | `std::find_if` comparing `.instance` |

### Reconstructed headers and the RedLib patch

The upstream `deps/red4ext.sdk` submodule is empty and the plugin's custom headers are not in any
checkout, so `macos/include/` carries exactly what the plugin uses:

- `RED4ext/Scripting/Natives/userSettingsVar.hpp` — forwards to the SDK's generated
  `user::SettingsVar`.
- `RED4ext/Scripting/Natives/userRuntimeSettingsVar.hpp` — `user::RuntimeSettingsVar`,
  `EConfigVarType`, `EConfigVarUpdatePolicy`, `EConfigVarImportPolicy`, the flags bitfield and the
  virtuals `RuntimeVariable` overrides; layout derived from the game's accessors (below).
- `RED4ext/Api/Version.hpp` — the SDK's `Api/ApiVersion.hpp` + `v1/Version.hpp` (RedLib includes
  the fork's path).
- `ModSettingsMacCompat.hpp` (force-included) — `RED4ext::ScriptInstance = void*`; v0-style
  `Sdk`/`PluginHandle`/`PluginInfo`/`EMainReason`/`Logger` aliases to `v1::`;
  `RED4EXT_SDK_LATEST`, `RED4EXT_API_VERSION_LATEST`, `RED4EXT_RUNTIME_INDEPENDENT`,
  `RED4EXT_SEMVER`; `UniRelocFunc`.
- `CyberpunkMod.hpp` — portable `TimeTracker`/`Profiler`.
- `ArchiveXL.hpp` — macOS port of ArchiveXL's consumer header (`GetModulePath` uses `dladdr` on a
  local anchor instead of `GetModuleFileNameW`).

`deps/red_lib/` is a minimal portability patch of RedLib: `using namespace RED4ext;` in
`Red::TypeInfoRegistrar`; `params.size`/`valueList.size` → `.Size()` and `.entries[i]` → `[i]`;
explicit `size_t{0}` in `ExtractScopedEnumName`; `-DRED4EXT_SDK_0_5_0` selects RedLib's
`Detail::AddressHashes` branch instead of the removed `RED4ext::Addresses` namespace; and the
`ClassDescriptorDefaultImpl::IsEqual/Assign` signatures adapted to the macOS SDK's
`const void*` overloads.

## Address tables

- **Link blocker (resolved):** nine `_tweakxl_*` flat-namespace imports (`tweakxl_rtti_async_id`,
  `tweakxl_serializable_counter`, `tweakxl_memory_vault`, the five vault operations and
  `tweakxl_class_vslot`) are referenced by `UniversalRelocBase::Resolve` from every translation
  unit. No installed image exports them — Codeware compiles the same definitions into
  `MacSupport.cpp`, CET into `MacVault.cpp`, and hidden definitions in another image cannot
  satisfy a flat-namespace lookup. So `macos/MacVault.cpp` compiles in this plugin's own copy with
  its own vault id band (`0x7FFB0000`; CET uses `0x7FFA0000`; each band is `0x10000` ids wide).
  `MacPools.inc` is the exported pool list the vault nodes are built from.
- **SDK table:** `macos/MacSdkRows.inc` is generated by `tools/gen_tables.py` from the spec
  (`MacSdkRows.spec.inc` + `MacSdkExtras.json`) — the DB rows, the derived audio/ink/time/camera
  rows and the plugin's own live hashes, 69 rows in total. The macOS CMake build writes a
  `sdk-overlay/RED4ext/Relocation-inl.hpp` whose `macOSAddressTable` block is replaced by
  `MacSdkRows.inc` and puts the overlay before the vendored SDK on the include path (the vendored
  SDK is never edited). Two rows stay intentionally `0x0` and fail closed (the audio
  `PlayDialogLine` and `SoundComponent::OnStopDialogLine` rows — no Epic anchor, no current mod
  calls them).
- **`CalcHash` shim:** `red::String::CalcHash` (hash 2583235069) has no standalone game function;
  a local signed-byte Java-31 shim in `Hooks/ApplyOverrides.hpp` replaces the reloc func.
- **Script-data dtor:** hash `3993832650` (`CScriptedDataEnvironment::~`) is `1:0x1a51374`
  (1040 B), not `1:0x3389d28` (a different virtual dtor); corrected through
  `data/db_corrections.json` + `tools/db_fix.py`.
- **`ink::SkipKey`** 3298233196 → `1:0x4b90e2c` (64 B, behavioural).
- **Keybinding capture closure** 3729004759 → `1:0x4b91e50` (see pad capture below); the hash is
  absent from the Epic DB, so `table_lint` reports the known `no-epic-anchor` status.

## Correctness fixes (the substantive changes)

### Native RTTI registration

RedLib's `RTTI_DEFINE_CLASS` / `RTTI_EXPAND_CLASS` only *describe* a type; the static registrar
lives in `Red::ClassDefinition<T>` (and `Red::ClassExpansion<T>` for `@addMethod`). Without
explicit instantiations (`template struct Red::ClassDefinition<…>;`) in `ModSettings.cpp` and
`ActionNameEx.cpp`, no registrar is emitted and `RegisterDiscovered()` queues nothing — redscript
then traps on load. The RedLib `IsEqual`/`Assign` portability patch (above) is what lets those
templates compile against the macOS SDK. `ModSettings` (IScriptable, 0x48 wrapper + impl) and the
six `ModConfigVar*` classes register in `CRTTISystem`.

### `RuntimeSettingsVar` models the standalone impl

The game's script-visible `user::SettingsVar` is a 0x48 wrapper whose impl pointer is at `+0x40`;
the plugin must model the standalone impl (`userSettings::Var`), not the wrapper: name `+0x08`,
groupPath `+0x10`, displayName `+0x18`, displayNameKeys `+0x20`, description `+0x30`, warning
`+0x38`, type `+0x40`, updatePolicy `+0x41`, importPolicy `+0x42`, flags `+0x44` (u32), order
`+0x48`, reason `+0x4c`, refCount `+0x50`; vtable at `2:0x19fb68` (GetType, dtors,
WasModifiedSinceLastSave, HasRequestedValue, IsDefault, RestoreDefault, SetRequestedValue,
AcceptChange, RejectChange, MarkAsSaved, LoadValue). The header derives from neither
`SettingsVar` nor a 0x88 layout.

### `IType::FromString` ABI

The SDK declares the Windows signature `(void* inst, const CString&)`; on macOS the game's vtable
`+0x78` method takes `(void* inst, const char* text, uint32_t len)` in `x2`/`x3`
(`CEnum::FromString` at `1:0x1a051bc` stores `x2`/`x3` as a `{ptr, len}` pair, strips an `Enum.`
prefix and FNV-1a hashes `len` bytes). Calling it through the Windows signature left garbage in
`x3`, so the hash loop ran over gigabytes: the first tick took ~90–99 s and could run off mapped
memory. The fix is a call-boundary shim, `MacTypeFromString.hpp` (`ModSettings::TypeFromString`),
read at vtable `+0x78` and used by every FromString call site. First tick dropped to 3.1–3.5 s;
menu at ~8 s. This also removed Dark Future's macOS start-service workaround (see
`docs/WINDOWS_TO_MACOS_PORTING.md` § 0, the Dark Future case study).

### Never call `prop->FromString` for an enum

`EInputKey::FromString` SIGBUSes on macOS (as does every mod-added enum's `FromString`).
`ReadValueFromFile` resolves an enum name through the `CEnum` tables instead: resolve the enum
type with `GetEnumByScriptName`; if the name is in `valueList`, write the int32 index; else look
it up with `EnumValueByName` (`hashList`/`aliasList`); unknown names keep the script default.
Boots then persist `IK_T`/`IK_Pad_DigitDown`.

### `EConfigVarType` order

The reconstructed enum had an extra `String = 3`, shifting `Name` to 4; every keybinding was then
reported as `IntList` and spawned the wrong selector. Game order (`InGameConfigVarType`):
`Bool=0, Int=1, Float=2, Name=3, IntList=4`.

### Script-data destructor: brokered by MacWall Gateway

Codeware owns `CScriptedDataEnvironment::~` (`1:0x1a51374`, hash `3993832650`) through its
cooperative hook chain, so a direct hook from Mod Settings is bypassed and `ProcessScriptData`
never runs. Instead Mod Settings exports `modsettings_process_script_data(void*)` and **MacWall
Gateway brokers the hash**: it chains onto `codeware_mac_hook_chain_attach` after Codeware loads,
calls the export with the environment, then forwards to the chain original (see
`docs/MACWALL.md`). Mod Settings' own macOS dtor hook
(`Hooks/CScriptedDataEnvironment_dtor.cpp`) is **Windows-only** — do not re-enable it on macOS or
the environment is processed twice.

### Bool toggles: multi-fire input and the packed controller

- **Multi-fire:** on macOS one mouse release reaches `OnRelease` once per input action bound to
  the button (~20 actions: click, select, use_item, buy_perk, equip_item, world_map_menu_fast_travel,
  …), so a Bool toggle flipped 10–20 times per click and persisted whichever write landed last
  (often `false`). Fix: `if !e.IsAction(n"click") { return false; }` plus unregister-before-register.
- **Packed controller:** the packed `settingsSelectorBool` widget uses the **custom**
  `ModStngsSelectorControllerBool` subclass (runtime `[ms] bool init ModStngsSelectorControllerBool`),
  while Native Settings UI and the vanilla settings rows use the base
  `SettingsSelectorControllerBool`. `SelectorControllers/ModStngsSelectorControllerBool.reds`
  renders the localized label + modified flag, sets `onState`/`offState`, forces the row
  interactive, and registers body click handlers that call `ModConfigVarBool.Toggle()` for Mod
  Settings rows. `ModStngsSelectorControllerBoolWrap.reds` keeps the base-class `Refresh`,
  `AcceptValue` and `Setup` wrappers (they forward via `wrappedMethod` when Mod Settings is
  inactive or the entry is not a `ModConfigVarBool`) but must **not** wrap `OnInitialize`:
  unregistering the native `OnLeft`/`OnRight` body callbacks there is global to every
  `SettingsSelectorControllerBool` row and breaks switches in Native Settings UI and vanilla
  Options.
- **`updatePolicy`:** `IRuntimeVariable.cpp` defaults to `ConfirmationRequired`. Changing the
  default to `Immediately` was considered and **dropped** — Apply works and the policy is fine;
  don't re-open it.
- **Keybinding display:** renders `<Input key="IK_…">` with an "Unbound" fallback; the old
  `PrepareInputTag(..., /key_bindings, …)` resolved through a mapping mod actions are not in and
  left the row blank.

### Pad keybinding capture (native detour)

- **Mechanism.** A keybinding row click (`ModStngsSelectorControllerKeyBinding.reds` `OnRelease`)
  calls `ModSettings.ArmPadCapture()` and then the vanilla `ListenForInput()`, which registers the
  game's raw-input capture closure (`1:0x4b91e50`, hash `3729004759`,
  `ink::SettingsSelectorControllerKeyBinding::CaptureClosure`). The closure builds the
  `KeyBindingEvent` and calls the controller's `OnKeyBindingEvent(e)`; the wrap's
  `IsListeningForInput()` branch stores the key (`ModConfigVarKeyBinding.SetValueName`), calls
  `Refresh()`, and the closure consumes the one event (`[controller+0xcc] = 1`).
- **Where pad keys were lost (vanilla).** Inside the closure: it requires `type == 2`
  (`IACT_Release`; mouse wheel 230 is special-cased), rewrites pad keys 136–141 (`IK_Pad_First`…
  `IK_Pad_Back_Select`) to 27 (`IK_Escape`, delivered as cancel — the row silently reverts), and
  builds no event at all for 142–155 (`IK_Pad_DigitUp`…`IK_Pad_Last`).
- **The detour.** `Hooks/ApplyOverrides.cpp` hooks hash `3729004759` at `1:0x4b91e50` (SDK table
  row in `macos/MacSdkRows.spec.inc` + `MacSdkExtras.json`, regenerated by `tools/gen_tables.py`).
  It is gated on `g_padCaptureArmed` so vanilla Options → Key Bindings is unchanged: when armed
  and the key is in `IK_Pad_First..IK_Pad_Last`, it stores the key in `g_pendingPadKey`, swaps
  `*key = IK_Escape` and `*type = 2` so the vanilla closure delivers its normal carrier, then
  restores the pointers. The pending key is **not** cleared in the detour because delivery at the
  closure's consumer is queued (a mutex-guarded `DynArray::push_back`, not a direct script call):
  `ArmPadCapture()` zeroes any stale value, and `TakePendingCaptureKey()` is the only consumer (it
  also disarms the flag on any delivered event, so Escape cancels and keyboard keys disarm the
  detour). The script wrap checks `TakePendingCaptureKey()` first: non-zero →
  `value.SetValue(IntEnum<EInputKey>(padKey))` + `Refresh()`; zero → the untouched
  keyboard/Escape paths.
- **Trace line.** Each captured pad event logs `[ms] capture pad key=<k> type=<t> value=<v>` on
  game stdout (the pre-force `type`; `type=2` means the detour's forced carrier is doing the
  work). No line for a pad press means the event never reached the closure.
- **Verified in game:** D-pad, triggers, analog stick and face buttons all bind and save;
  keyboard capture, Escape cancel, mouse wheel, Bool rows and the vanilla key-binding screen are
  the regression set.

## macOS provisioning (not the Windows one)

- **Scripts are compiled, not added.** RED4ext 1.29.1 does not run `scripts->Add` (it leaves
  `Global_ExecuteProcess` unhooked), so stage all 16 `.reds` under `r6/scripts/mod_settings` and
  compile with the game's `scc` into `r6/cache/modded/final.redscripts` (look for
  `Output successfully saved`). **Never put `packed.reds` in the plugin folder** — its presence
  makes the plugin delete `r6/scripts/mod_settings`.
- **`Module.reds` matters to other mods.** Mods gate their listener registration on
  `@if(ModuleExists("ModSettingsModule"))`. The staged `Module.reds` is the one generated from
  `src/redscript/Module.reds.in` (for 0.2.30, tracked at `redscript/Module.reds`); without it Dark
  Future, Trigger Mode Control and They Will Remember compiled their "not installed" branch and
  settings never reached them at runtime. **Every staging of Mod Settings' scripts must include
  `Module.reds`.**
- **Archive:** `ModSettings.archive` + `ModSettings.archive.xl` load from `archive/Mac/mod`.
  Calling `ArchiveXL::RegisterArchive` directly traps during post-load on 2.5, so macOS does not
  call it.
- **Selector controllers:** the tracked `redscript/SelectorControllers/*.reds` overlay must be
  staged under `r6/scripts/mod_settings/SelectorControllers/` and compiled with the rest.

Deployment (after `scripts/build_modsettings.sh`):

```bash
GAME="${GAME:-/Users/Shared/Epic Games/Cyberpunk2077}"
cp <build-dir>/mod_settings.dylib "$GAME/red4ext/plugins/mod_settings/"
# stage the .reds under r6/scripts/mod_settings (including Module.reds and SelectorControllers/)
(cd "$GAME" && engine/tools/scc -compile r6/scripts -outputCacheFile r6/cache/modded/final.redscripts)
# archive: ModSettings.archive + ModSettings.archive.xl -> archive/Mac/mod
```

Launch with `-scriptsBlobPath=r6/cache/modded/final.redscripts` (see
`config/launch_epic_modded.sh`); leave `r6/cache/final.redscripts` untouched.

## Tracing

CET's `Log`/`LogChannel` hooks install but never receive script calls, and plugin `sdk->logger`
output does not reach `red4ext/logs`. Script-visible tracing therefore goes through `MacTrace.hpp`
(one flushed `[ms] …` line on game stdout) and the script-visible `ModSettings.MacLog(text)`.

## Open items

- `ModSettings.GetVars` returns `DynArray<Handle<IScriptable>>` in C++ while the script declares
  `array<ref<ConfigVar>>`; it works, but tightening it needs a typed accessor.
- The two `0x0` audio rows stay fail-closed (no mod calls them).
- The Int32 value path and the pad-key capture path have been exercised in game; a full
  Float/List/key-variable pass through a real mod's settings and the Options → Controls
  single-click rebind check (ITP and Mod Settings both wrap `OnRelease`) are the open regression
  set.

See also: `docs/WINDOWS_TO_MACOS_PORTING.md` (the reusable procedure), `docs/JOURNEY.md` (the
Codeware/CET campaign), `docs/MACWALL.md` (the MacWall gateway that brokers the script-data
destructor).
