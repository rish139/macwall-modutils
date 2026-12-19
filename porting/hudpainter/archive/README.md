# Retired HUD Painter importer fix

Two files, retired on 2026-12-20 and **not installed** — do not stage or compile them:

- `zz_HudPainterImporters.reds` — the redscript that registered `Resource/Loaded` for every importer
  path and replaced each `MainColors.*` reference with the active preset's colour before the style
  compiled.
- `importers.json` — the target list: 97 inkstyles that import `main_colors`.

They were removed from `r6/scripts/HUDPainter/` and the script cache recompiled without them.

Why: an A/B test on 2026-12-20 with the `FROST WHITE PURPLE` preset active measured 31 points across
main menu, HUD in world and hub inventory and found no visible difference at boot between runs with
and without the fix. The likely reason is load order: an importing style is compiled only after
`main_colors.inkstyle` has loaded and HUD Painter has patched it, so it copies the preset's colours
anyway.

Kept as a worked example of patching importer references at Resource/Load. The engine behaviour it
was built on is still real: importing styles copy resolved `MainColors.*` values when compiled
(`0x104cf9084`) and never refresh them, so a preset change through Apply reaches them only after a
restart.
