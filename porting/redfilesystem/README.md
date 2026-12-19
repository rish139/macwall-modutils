# RedFileSystem — macOS arm64 port (Epic 2.5.0)

RedFileSystem (Nexus 13378) is a modders' dependency plugin by Louis Poirier (Rayshader): it adds
file I/O natives to redscript (per-mod storage under `r6/storages/<Name>/` plus a shared storage).
HUD Painter requires it (>= 0.9.0). RedData is its optional JSON partner (already ported and
installed).

- **Upstream:** [rayshader/cp2077-red-filesystem](https://github.com/rayshader/cp2077-red-filesystem)
  (MIT), tag **v0.16.1** (`722d013313efaf2ce092f160864856e007af5871`), published for Windows 2.5.
- **Source copy used for the build (gitignored):** `out/red-fs-src` (git clone at v0.16.1;
  `deps/RedData` submodule = the header-only RedData API v0.5.0 on its `api` branch).
- **Artifact:** `out/redfs-build/RedFileSystem.dylib` → installed to
  `<game>/red4ext/plugins/RedFileSystem/RedFileSystem.dylib` by `scripts/install_epic.sh`.

The zip's `r6/scripts/RedFileSystem/{LICENSE,RedFileSystem.reds}` are staged through
`macwall_admit.py --apply red_file_system` (`exclude:` drops the Windows `RedFileSystem.dll`).

## Runtime class (playbook §2)

Class **(d) data/native registration** with **(a)** resolver semantics on Windows. `Main(Load)` calls
`Red::TypeInfoRegistrar::RegisterDiscovered()` then `FileSystem::load()` (creates/migrates
`<game>/r6/storages`, logs `RedFileSystem has been enabled.`). It registers 4 native classes
(`FileSystem`, `FileSystemStorage`, `File`, `AsyncFile`), 1 native struct (`FilePromise`) and 2 enums
through RedLib. There are **no hooks**, and **no game file-system internals** are called — file I/O
is plain C++ `std::filesystem`/iostreams. The only game addresses are the header-only SDK's inline
resolvers (RTTI/CNamePool/allocator hashes, all verified DB rows) plus one Mac-only row for the job
system (below). The earlier manifest note that it "needs Epic anchors for game file-system internals"
was wrong.

## Build

```bash
git clone https://github.com/rayshader/cp2077-red-filesystem out/red-fs-src
git -C out/red-fs-src checkout v0.16.1
git -C out/red-fs-src submodule update --init deps/RedData

cmake -S porting/redfilesystem/macos -B out/redfs-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out/redfs-build
codesign --force --sign - out/redfs-build/RedFileSystem.dylib
```

| dep | pin | how |
|---|---|---|
| RED4ext.SDK | `upstream/RED4ext.SDK-macos` | include path only, header-only |
| RedLib | psiberx/cp2077-red-lib `48cb21d4` | reused from `porting/reddata/deps/RedLib` (same pin, four macOS fixes + the GetFunction fallback below) |
| RedData API | rayshader/cp2077-red-data `api` `26b9608` (v0.5.0, header-only) | `out/red-fs-src/deps/RedData/include`, `HAS_REDDATA`; the runtime partner is the installed RedData 0.11.1 plugin |

No simdjson/stduuid/CoreFoundation (unlike RedData); no `red-cli` post-build pack step.

## macOS changes

1. **Address-table overlay** — `RedFileSystemSdkRows.inc` (355 rows) replaces the fork's
   `macOSAddressTable` in a generated copy of `RED4ext/Relocation-inl.hpp` (same splice as the RedData
   and Mod Settings ports). Spec = all 354 verified Epic 2.5.0 DB rows plus the **Mac-only**
   `MacJobSetLocalThreadParam` row `0xC0DE0010 -> 0x4b00104` (from the Codeware/CET Epic overlay;
   `MacSdkExtras.json`). That row is what `JobQueue`/`AsyncFile` needs — it is not a DB/anchor entry
   (`tools/gen_tables.py --extra` supplies it). Regenerate:

   ```bash
   python3 tools/gen_tables.py --only sdk --emit inc \
     --sdk-from porting/redfilesystem/macos/RedFileSystemSdkRows.spec.inc \
     --extra porting/redfilesystem/macos/MacSdkExtras.json \
     --outdir out/redfs-build/tables --prefix redfs --fail-on-missing
   cp out/redfs-build/tables/redfs_sdk.inc porting/redfilesystem/macos/RedFileSystemSdkRows.inc
   ```

2. **Hidden visibility (`CXX_VISIBILITY_PRESET hidden`, `VISIBILITY_INLINES_HIDDEN ON`)** — the entry
   points carry `RED4EXT_C_EXPORT`. Without this, the header-only SDK's weak statics
   (`__ZZN7RED4ext18UniversalRelocBase7ResolveEjE17macOSAddressTable` / `…E9imageBase`) are exported
   and interposed by the first-loaded plugin's copy (TweakXL): the plugin then resolves through
   *TweakXL's* table, which lacks newer rows, and `Resolve(0x6eff1bd2)` (JobInternalHandle_Acquire)
   returned 0 → SIGSEGV in `JobQueue::JobQueue` on the first `AsyncFile` call. With hidden visibility
   the dylib exports only `_Main`, `_Query`, `_Supports` and RTLD_GLOBAL interposition can no longer
   swap the table. (RedData's CMakeLists got the same setting.)
3. **Vault stand-ins** — `MacVault.cpp` + `MacPools.inc` copied from `porting/reddata/macos/` with
   the next free id band (`0x7FF80000`, serializable counter +1<<55 after RedData); diag switch
   `REDFS_MAC_DIAG`.
4. **RedLib additions** (in the shared `porting/reddata/deps/RedLib`):
   - `GetFunction(CName)` falls back to `CRTTISystem::funcs` (the CName-keyed map at `CRTTISystem+0xA0`)
     when the game's `GetFunction` returns null. On macOS 2.5 `GetFunction` can miss a native global
     that is present in the map (the same miss Codeware works around in `MacPublishGlobal`), which
     made `RedData::IsDetected()` false and broke `File.WriteJson`/`ReadAsJson` (`jsonWrote=false`).
     With the fallback, `RedData.Json.ParseJson` is found and JSON round-trips.
5. **Source patches** (`out/red-fs-src/src/FileSystem.cpp`, macOS branches; `#if defined(__APPLE__)`):
   - `get_game_path()` — `dladdr` on the plugin function, ascend 4 parent paths
     (`…/red4ext/plugins/RedFileSystem/RedFileSystem.dylib` → game root);
   - `detect_mo2()` — false (no MO2 `usvfs_x64.dll` on macOS);
   - `get_error_message()` — `std::error_code(errno, std::generic_category()).message()` instead of
     `strerror_s`.
   `Utils.h` gets explicit `<algorithm>`/`<cctype>` and casts `std::tolower` through `unsigned char`.
6. **CMake** — `porting/redfilesystem/macos/CMakeLists.txt`: arm64 / 15.5, `-undefined dynamic_lookup`,
   `RedFileSystemMacCompat.hpp` force-included to set `RED4EXT_V1_RUNTIME_VERSION_LATEST` →
   `INDEPENDENT` (the loader expects 2.5.0.0; same fix as RedData), `RED4EXT_HEADER_ONLY` defined
   (inlines `CreateFileVer`/`CompareFileVer` — otherwise `Query` crashes at load).

## Runtime notes / gotchas

- **Storage roots:** per-mod storage `FileSystem.GetStorage("<Name>")` requires `[A-Za-z]{3,24}`,
  `shared` is rejected, and a name can be accessed only once per session (a second call revokes it
  permanently); the directory is created under `<game>/r6/storages/<Name>/` (shared:
  `r6/storages/shared/`). `get_game_path()` assumes the plugin sits in
  `red4ext/plugins/RedFileSystem/` — true for our install layout.
- **Path safety:** `restrict_path` canonicalises and requires the target under the storage dir;
  traversal attempts return `FileSystemStatus.Denied` (probe: `Exists("../redfs_escape.txt")` →
  `Denied`).
- **Async path:** `AsyncFile` dispatches a game `JobQueue` job; the Mac-only
  `MacJobSetLocalThreadParam` row above is required. Verified in game: async write → promise
  resolve callback → async read → callback (`[RedFSAsyncProbe] asyncText=async-ok exists=true`).
  (The `Large tick time detected 29.5-29.6 s` seen on two later boots is unrelated: the following
  lines in the log are the Epic platform login timeout — `GameServicesEpic: … Failed to log in,
  invalid auth` / `Updating Platform SDK Config, Time: 29.6` — and a boot without any probe showed
  the same 29.6 s tick. Baseline first tick with no login stall is ~3.1 s.)
- **RedData JSON bridge:** `File.WriteJson` / `ReadAsJson` call the redscript globals
  `RedData.Json.ParseJson` etc. through the header-only RedData API; requires the installed RedData
  plugin (v0.11.1) and the RedLib `GetFunction` fallback above.
- Upstream quirks kept byte-for-byte: `AsyncFile::read_as_base64` failure path does not return after
  `reject()`; the `ReadAsJson` native wrapper exposes `Handle<IScriptable>` while the reds declares
  `ref<JsonVariant>`.

## Verification

- `codesign --verify --strict out/redfs-build/RedFileSystem.dylib` — PASS
- `red4ext_plugin_check <db> out/redfs-build/RedFileSystem.dylib` — `OK` (the macOS rebuild resolves
  from its own baked table, not `RED4ext_ResolveAddress`)
- `python3 tools/plugin_loadcheck.py --dylib out/redfs-build/RedFileSystem.dylib` — **LAYER 1 PASS**
- Boots (`launch_check.py --expected-plugins 8 --require-plugin RedFileSystem`): menu reached,
  **8 plugins loaded**, `RedFileSystem (version: 0.16.1, author(s): Rayshader) has been loaded`,
  0 attach failures, no crash markers.
- In-game probes (throwaway redscript, `ModSettings.MacLog` → `[ms] script: …`; removed afterwards):
  - sync: `[RedFSProbe] wrote=true back=redfs-probe-ok exists=true isFile=true size=14
    name=redfs_probe.txt ext=.txt abs=…/r6/storages/shared/redfs_probe.txt jsonWrote=true
    json={"hello":"world","n":42} traversalDenied=true` — files confirmed on disk under
    `r6/storages/shared/`;
  - async: `[RedFSAsyncProbe] asyncText=async-ok exists=true`.
- Probe scripts, storage test files and the `r6/storages` directory were removed afterwards and the
  script cache recompiled (`RedFSProbe` count 0).
