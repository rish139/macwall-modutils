# RedData — macOS arm64 port (Epic 2.5.0)

RedData (Nexus 14139) is a modders' dependency plugin by Louis Poirier (Rayshader): it adds JSON
parsing/formatting and UUID generation to redscript. HUD Painter requires it (>= 0.4.2).

- **Upstream:** [rayshader/cp2077-red-data](https://github.com/rayshader/cp2077-red-data) (MIT),
  tag **v0.11.1** (`94581f733b22accdfc11f1712a708588eabfa492`), published for Windows 2.5.
- **Source copy used for the build (gitignored):** `out/red-data-src` (git clone, checkout v0.11.1).
- **Artifact:** `out/reddata-build/RedData.dylib` → installed to
  `<game>/red4ext/plugins/RedData/RedData.dylib`.

The zip's own `r6/scripts/RedData/*.reds` are staged through `macwall_admit.py --apply red_data`
(`exclude:` drops the Windows `RedData.dll`); the dylib is installed by `scripts/install_epic.sh`
from the build directory, like MacWall Gateway.

## Runtime class (playbook §2)

Class **(d) data/native registration**. `src/main.cpp` `Main(Load)` only calls
`Red::TypeInfoRegistrar::RegisterDiscovered()`; `Query`/`Supports` are the standard v1 entries.
There are no hooks, no `RED4ext_ResolveAddress` calls and no address table in the plugin's own
code: the plugin registers 1 enum, 6 native classes, 1 struct and 3 global script functions into
`CRTTISystem` through the vendored RedLib. Everything it touches at runtime comes from the
header-only RED4ext SDK, so it needs **no new Epic anchors** — every hash on its path is a verified
row of `data/epic25_db.json` (all 354 verified rows are in the generated table, below).

## Build

```bash
# one-time source + header-only dep used by the build
git clone https://github.com/rayshader/cp2077-red-data out/red-data-src
git -C out/red-data-src checkout v0.11.1
git clone --depth 1 --branch v1.2.3 https://github.com/mariusbancila/stduuid out/reddata-deps/stduuid

cmake -S porting/reddata/macos -B out/reddata-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out/reddata-build
codesign --force --sign - out/reddata-build/RedData.dylib
```

Dependencies:

| dep | pin | how |
|---|---|---|
| RED4ext.SDK | `upstream/RED4ext.SDK-macos` (codeman101 fork, v1.0.0) | include path only, header-only |
| RedLib | psiberx/cp2077-red-lib `48cb21d4` (the pin in RedData's submodule) | tracked copy `porting/reddata/deps/RedLib` with the macOS fixes below |
| simdjson | Homebrew 5.4.1 headers + `libsimdjson_static.a` | static link (upstream FetchContent pin is v5.3.0; the plugin uses the deprecated-but-present `simdjson::dom` API) |
| stduuid | v1.2.3 | `out/reddata-deps/stduuid/include` (header-only) |
| CoreFoundation | system framework | stduuid's `UUID_SYSTEM_GENERATOR` uses `CFUUIDCreate` on Apple platforms |

## macOS changes (all mechanical, no plugin logic changed)

1. **Address-table overlay** — `porting/reddata/macos/RedDataSdkRows.inc` replaces the fork's
   `macOSAddressTable` block in a generated copy of `RED4ext/Relocation-inl.hpp` (same splice trick
   as `porting/modsettings/macos/`). Regenerate with:

   ```bash
   python3 tools/gen_tables.py --only sdk --emit inc \
     --sdk-from porting/reddata/macos/RedDataSdkRows.spec.inc \
     --outdir out/reddata-build/tables --prefix reddata --fail-on-missing
   cp out/reddata-build/tables/reddata_sdk.inc porting/reddata/macos/RedDataSdkRows.inc
   ```

   The spec lists all 354 verified Epic 2.5.0 DB rows (the fork's own table carries stale RVAs for
   another build, and the SDK's unknown-hash path warns and returns 0).
2. **Vault stand-ins** — `porting/reddata/macos/MacVault.cpp` + `MacPools.inc` are the shared
   nine `tweakxl_*` symbols every Mac plugin has to carry; RedData takes the next free id band
   (`0x7FF90000` RTTI async id, serializable counter +1<<56 after Mod Settings). Diag switch:
   `REDDATA_MAC_DIAG`.
3. **RedLib macOS fixes** (tracked copy in `porting/reddata/deps/RedLib`):
   - `Red/Alias.hpp`: `using RED4ext::Handle;` hides the global `Handle` typedef from `<MacTypes.h>`
     (pulled in by `<mach-o/dyld.h>`), which made unqualified `Handle<T>` ambiguous.
   - `Red/TypeInfo/Registrar.hpp`: `GetCurrentThreadId()` → a hash of `std::this_thread::get_id()`.
   - `Red/TypeInfo/Definition.hpp`: `IsEqual` override returns `const bool` (the fork's base
     signature; clang checks the return type exactly).
   - `Red/Utils/Resources.hpp`: the fork's `ResourceLoader` has no `bank` member — `FetchResource` /
     `FetchCachedResource` return an empty handle on `__APPLE__` (unused by RedData).
4. **CMake** — `porting/reddata/macos/CMakeLists.txt`: arm64 / deployment target 15.5, `RedData`
   dylib with no `lib` prefix, `-undefined dynamic_lookup`, `RED4EXT_C_EXPORT` entry symbols
   exported, `__fastcall` neutralised, CoreFoundation linked. `CXX_VISIBILITY_PRESET hidden` +
   `VISIBILITY_INLINES_HIDDEN ON` (entry points stay exported via `RED4EXT_C_EXPORT`): added after the
   RedFileSystem port found the header-only SDK's weak `Resolve` statics (`macOSAddressTable`,
   `imageBase`) were interposed by TweakXL's copy, so this plugin's generated table was ignored at
   runtime; with hidden visibility the dylib exports only `_Main`/`_Query`/`_Supports` (plus the
   static simdjson symbols). The RedLib `GetFunction(CName)` fallback to `CRTTISystem::funcs` (+0xA0)
   was added for RedFileSystem's `RedData::IsDetected()` / `CallGlobal` and applies here too. The
   upstream post-build `red-cli` pack step (Windows) is not used.

## Verification

- `codesign --verify --strict out/reddata-build/RedData.dylib` — PASS
- `<game>/red4ext/bin/red4ext_plugin_check <game>/red4ext/bin/x64/cyberpunk2077_addresses.json out/reddata-build/RedData.dylib` — `OK`
- `python3 tools/plugin_loadcheck.py --dylib out/reddata-build/RedData.dylib` — **LAYER 1 PASS**
  (arm64, minos 15.5, adhoc, 0 unresolved non-weak symbols; layer 2 dlopen is informational and
  crashes for every plugin of this class because the game image is absent)
- Boot: 7 plugins loaded, 0 attach failures; a throwaway redscript probe calling
  `RedData.Json.ParseJson` / `UUID.Generate` prints its result (`[RedDataProbe] ...`) — recorded in
  the manifest notes. Rebuilt 2026-12-19 with the hidden-visibility setting and re-verified in the
  8-plugin boot `red_fs_final2`: `RedFSFinalProbe` called `RedData.Json.ParseJson` +
  `WriteJson`/`ReadAsJson` through RedFileSystem (`json={"k":1}`).

## Known notes

- `RedData.Json.reds` declares `JsonObject.RemoveKey -> Bool` while the C++ returns `void` — an
  upstream mismatch kept byte-for-byte.
- `ParseJson` only accepts a top-level object or array (scalars return a null handle).
- simdjson was linked from Homebrew (built for a newer macOS minos, linked with a warning);
  rebuild it from source at 15.5 if a deployment-target-clean artifact is wanted.
