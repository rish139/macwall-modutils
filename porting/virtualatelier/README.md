# Virtual Atelier — store registration diagnostic

Symptom: Virtual Atelier 1.6.4 ran without crashing once MacWall guard #3 was in place, but All
Vanilla Clothes Atelier Store (1.0) listed no items.

Static findings: the old mod compiles against 1.6.4 and its `AddStore` calls match the current
signature (8 params, two optional). Virtual Atelier queues `VirtualShopRegistration` from its wrap
of `gameuiInGameMenuGameController.OnInitialize` (VirtualAtelierStoresSystem.reds:574); every store
mod answers it with a `cb func` on the same class. Nothing downstream drops a registered store, so
the diagnostic had to establish whether the event reached the handlers on macOS or whether guard #3
dropped it.

## Result of the diagnostic run

Registration works: both probe handlers receive the event at world load, and the search page
lists 1,503 items (1,062 + 441), so the old store mod needs no update. The remaining fault is that
MacWall guard #3 drops Virtual Atelier's UI events (blank results page).

## Resolution

The root cause is in the address DB, not in Virtual Atelier: the `InkLayer_AttachWidgetTree` row
pointed at the wrong clone, so controllers were owned by the layer's animation processor instead of
the layer proxy and their events were dropped by the dispatch guard. With the row corrected to
`1:0x4c6e798` (see `docs/RE_NOTES.md`), skips are zero and the store lists its items. MacWall
guard #3 also redirects events to a known layer target instead of dropping them when the target is
not a proxy at all (`docs/MACWALL.md`).
