# Always First Equip — compile shim

Always First Equip 2.2.3 calls `EquipmentBaseTransition.TryConsumeNeedFirstEquipDualWield`
(`alwaysFirstEquip.reds:1023`), which neither the mod nor the game 2.5.0 scripts define, so scc
fails with `UNRESOLVED_METHOD`. `AlwaysFirstEquipShim.reds` adds it and returns `false`.

Cost: when a dual-wield pair forms, the first-equip animation is no longer forced and dual-wield
draws can consume the weapon's repeat cooldown; first draws and the repeat roll are unchanged.

Installation requires no manual step: `macwall_admit.py --apply always_first_equip` stages the shim.
The mod zip ships no such file, so the manifest entry declares it as `stage_files` (repo-owned code):

```yaml
    stage_files:
      - from: porting/alwaysfirstequip/AlwaysFirstEquipShim.reds
        to: r6/scripts/zz_modkit_compat/AlwaysFirstEquipShim.reds
```

Admit resolves that declaration before it snapshots (`_stage_file_ops`; a missing source or a
destination outside `r6/tweaks/`, `r6/scripts/`, `r6/input/`, `archive/Mac/mod/` is refused),
includes the destination in the targeted pre-apply snapshot, copies it atomically next to the zip
members, and lists it in the admit report under `### Atomic staging`. `macwall_remove.py` reads
exactly that list, so removing the mod deletes the shim too (and recompiles, since it is a `.reds`
under `r6/scripts/`). `--plan always_first_equip` prints the declared copy as a `[stage_files]`
line.

Remove it if a later version of the mod defines the method itself (scc would then report a
duplicate method): drop the `stage_files` entry from the manifest before admitting that version.
