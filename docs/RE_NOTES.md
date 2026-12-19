# Reverse-engineering notes: the ink clone pairs

Two address findings on the Epic 2.5.0 macOS arm64 binary. Both were single-row corrections in
`data/epic25_db.json` (through `data/db_corrections.json` + `tools/db_fix.py`) and in Codeware's
baked rows. Both rows had been exact `LC_FUNCTION_STARTS` entries and passed `table_lint`.

The shared lesson: **an exact function start is not identity.** Two functions can be byte-identical
or near-identical in body shape; enumerate callers and read the one differing instruction before
trusting a row.

---

## InkWidgetLibrary_AsyncSpawnFromLocal (118698863 / 2342073570): the Epic rows point at a dead twin

Binary: the Epic 2.5.0 macOS arm64 build.

### Finding

The game has two functions with the same body shape: look an item up in a widget library by CName
(`lib+0x40` entries, stride 0x38, name getter `1:0x4cb8c74`), then hand the entry to
`1:0x4cb7f68(entry, info, flag)`:

- `1:0x4cfbc58` (300 B): first reads the controller-injection flag `0x9af3888` (`ldrb; cmp #1`)
  and, when it is 1, branches to the game's own "Item:Controller" path `1:0x4b06e7c`; otherwise the
  inlined lookup. **Callers:** `1:0x4c69648` and `1:0x4c6e49c` (tail calls from the twin ink-layer
  spawning functions next to `AttachWidgetTree`) and `1:0x4b06edc`. Every other public spawn
  function (sync local `0x4cfc208`, sync external `0x4cfc428`, async external `0x4cfbf50`) has the
  same flag check; the 7 readers of the flag are exactly those functions, this one and
  `FinishAsyncSpawn`.
- `1:0x4cfbd84` (the stored rows): the same lookup without the flag check and **no direct callers**
  (`bl`/`b` scan of `__TEXT`).

Fourth argument: a bool (callers build it with `cset w3` / `mov w3, #0`; `0x4cb7f68` stores it with
`strb`), so the declared `bool(lib&, InkSpawningInfo&, CName, bool)` matches `0x4cfbc58`.

### Runtime evidence

In every traced run there is not a single `spawn async-local` line, while sync local/external and
async external fire hundreds of times. Virtual Atelier's virtual grids (store cards
`AtelierStoreItem:VirtualAtelier.UI.AtelierStoresListItemController`, item tiles
`StoreItemBig/Small:...`) spawn their rows asynchronously through the layer spawning path →
`0x4cfbc58`, whose inlined lookup compares the FULL "Item:Controller" hash with the library's item
names, finds nothing and spawns nothing: the grids get their data (Virtual Atelier's trace showed
2 stores / 1503 items) but never a row. Codeware's split hook (and ArchiveXL's InkSpawner
extension, same hash through the address DB) sat on the dead twin.

### Correction

`118698863` and `2342073570`: `1:0x4cfbd84 → 1:0x4cfbc58` (DB + Codeware's baked rows).

---

## InkLayer_AttachWidgetTree (2050958960): the Epic row points at the wrong clone

Binary: the Epic 2.5.0 macOS arm64 build (`Cyberpunk2077`, arm64, UUID `C2BDBD51-…`).

### Finding

The game has two byte-identical 1688-byte functions, `1:0x4c69904` (the stored row) and
`1:0x4c6e798`. An instruction-level diff (branch targets normalized) finds exactly one difference:

    1:0x4c69ec0: add x1, x19, #0x70   |   1:0x4c6ed54: add x1, x19, #0x90

That instruction builds the owner handle passed to the controller-owner setter `1:0x4b599c0`
(`controller+0x50`) for every logic controller collected by the widget-tree walk; `x19` is the
function's `x0`. The `x2` argument (the proxy handle) is NOT used for that assignment in either
clone.

- The macOS SDK's `ink::Layer` (`Scripting/Natives/inkLayer.hpp`) lays out
  `+0x60 controllerProcessor`, `+0x70 animationProcessor`, `+0x90 layerProxy`.
- The caller of `0x4c6e798` (`1:0x4c6dff0`, the only caller) reads `[x0+0x60]` and calls a virtual
  at `vt+0x1a0` on `x0`: an `inkLayer`. Callers of `0x4c69904` (`1:0x4c691dc`, `1:0x4b0490c`) read
  `[x0+0x171]`, past the end of `inkLayer`: a different, larger class whose proxy handle is at
  `+0x70`.
- Codeware calls the row with `x0 = layerProxy->layer.Lock()`, an `inkLayer`, so with `0x4c69904`
  every controller it attaches gets `inkLayer+0x70` = the layer's **animation processor** as its
  owner instead of the proxy.

### Runtime evidence

Virtual Atelier's controllers (Codeware inkComponent, vtable in `Codeware.dylib` `0x127f18878`) had
`owner50 = {ptr=0x71b5252830, vtable image 0x7cd1490}`, `owner60 = null`, `mode_flag = 0`; the
target object has a self weak handle at `+0x08` and four EMPTY DynArrays at `+0x38..+0x68` (an
animation processor with no running animations). Every event queued by those controllers went to
`1:0x4c77f04` (LayerProxy dispatch) with that object and was dropped, leaving a blank Results page:
the Results button (`VirtualAtelierControlClickEvent`), store sounds, etc. (The MacWall dispatch
guard now redirects such events to a known pair-A/pair-B layer target instead of dropping them;
the row fix remained the root-cause repair — skips fell to zero afterwards.)

### Correction

`2050958960 InkLayer_AttachWidgetTree: 1:0x4c69904 → 1:0x4c6e798` (DB + Codeware row).

The Steam-2.3.1 kit's row (`1:0x48DB648`) and the codeman101 Steam row (`0x42D3A38`) cannot be
compared directly (other builds); the "Not the clone 0x48D6834" note in the source shows the clone
pair was known but the wrong one was carried to Epic.
