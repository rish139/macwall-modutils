# Immersive Timeskip 2.2.3: controller use on macOS

`macwall_admit.py --apply immersive_timeskip` flips the mod's own config switch (author-sanctioned,
`r6/scripts/ImmersiveTimeskip/Config.reds:4-5`: "Replace false with true if you want to replace
vanilla timeskip menu as well"):

    public static func ReplaceIngameTimeskip() -> Bool = true

The edit is compat rule `file-edit.immersivetimeskip-replace-timeskip` in `data/compat_rules.json`
(class `file_edit`, one anchored line replacement): `macwall_admit` / `macwall_reconcile --apply`
run it right after staging the zip member, so the mod installs unmodified and a re-admit re-applies
the switch instead of reverting it. The rule matches nothing once the line reads `true`, so applying
it twice changes nothing; the mod's comment line and every other byte of `Config.reds` (CRLF line
endings included) are left alone. Nothing has to be re-applied by hand after a re-admit — the zip
is the pristine original.

With it, the hub menu's **Skip Time** button (Back/Select on a PS5 pad) opens Immersive
Timeskip's menu, so a controller needs no hotkey.

Why not a pad hotkey: the hotkey (`r6/input/ImmersiveTimeskip.xml`, action `immersive_time_skip`, fires on
release OR a 0.6 s hold) is captured by Mod Settings through the game's `KeyBindingEvent`, which the keyboard/mouse
bindings screen raises for keyboard/mouse keys only, so pad buttons cannot be bound there (Mod
Settings later gained its own pad-capture detour for its keybinding rows; see
`porting/modsettings/README.md`). A pad button can be added in the XML instead, but in Exploration
and VehicleDrive every face button, shoulder, trigger, stick click and D-pad direction already has
a vanilla action, and a tap would fire both. The engine's combo keys are taken too: L1+R1 = Iconic
cyberware, L1+Back/Select = PatternMatchingToggle (Locomotion), L1+Start = GyroAimingToggle
(CameraMovement).
