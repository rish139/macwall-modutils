# HUD Painter — preset and limits (Epic 2.5 macOS)

HUD Painter recolours only `styles[0]` of `base\gameplay\gui\common\main_colors.inkstyle` (and the Johnny
theme). About 97 other inkstyles (`main_style`, `dialogs_popups`, `hub_menu_style`, `dpad_style`, tooltips,
HUD widgets — listed in `archive/importers.json`) import `main_colors` and hold `inkStylePropertyReference`
values such as `MainColors.Blue`. When the game compiles one of those styles it **copies** the resolved
colour into the style's own runtime data (`0x104cf9084` → resolver `0x104cf8358`) and never updates it, so
a preset change through HUD Painter's Apply reaches those importing styles only after a restart (the next
launch applies the active preset fully at boot). Earlier reports of vanilla blues in the pause menu,
main-menu headers and input hints came from the Icy Frost preset's own design (its red family is sky
blue), not from unpatched importers.

HUD Painter runs with no repo-owned script: its zip is untouched and it relies on the framework/port fixes
(Codeware names + state persistence, RedData, RedFileSystem).

## Retired: importer fix (2026-12-20)

`zz_HudPainterImporters.reds` and `importers.json` (97 styles) were installed in `r6/scripts/HUDPainter/`
and patched each importer's `MainColors.*` references with the active preset's colours at Resource/Load.
On 2026-12-20 they were removed from the game and the script cache was recompiled without them; the two
files now live in `archive/`.

Why: an A/B test on 2026-12-20 with the `FROST WHITE PURPLE` preset active compared screenshots with the
fix (A) and without it (B) at 31 points across the main menu, HUD in world and hub inventory. Hub: 13 of
15 points identical, 2 differ by 1 RGB unit. Main menu: 4 of 5 identical (the fifth changed only because B
showed a controller button glyph). HUD: same colours, small brightness shifts from the different scene
behind the translucent HUD. Neither run shows vanilla blue or Icy Frost's sky blue anywhere. The likely
reason is load order: an importing style is compiled only after `main_colors.inkstyle` has loaded and HUD
Painter has patched it, so it copies the preset's colours anyway.

Limits: importing styles do not re-patch on Apply — a preset change takes effect on the next launch.
Literal-colour styles (`buttons_pause_menu.inkstyle`, `common_button.inkstyle`) and
`base_buttons.inkwidget`'s nonexistent `MainColors.MindBlue` stay unpainted by design.

## Preset `FROST WHITE PURPLE.json`

In `porting/hudpainter/` and `r6/storages/HUDPainter/`: Icy Frost with blue/cyan → soft lavender-white,
Active*/accent keys → purple. User-confirmed.
