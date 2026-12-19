# Extra Iconics — ScyllaAndCharybdis `attachmentSlot` escape

The mod ships `r6/tweaks/SeijaxIconics/ScyllaAndCharybdis.yaml` with four `!append` nodes of type
`Prereqs.WeaponSlotHitPrereqCondition` whose `attachmentSlot` is a bare flat
(`AttachmentSlots.WeaponLeft` / `AttachmentSlots.WeaponRight`). TweakXL validates the appended
TweakDB record against its reflection (ExtraFlats/InheritanceMap), which does not know that field
on the runtime class, so those four nodes need the TweakXL escape hatch: `$props: AutoFlats` on the
node plus an explicit `TweakDBID("...")` value (boot-verified 0 ERROR / 0 WARN).

The fix is a rule, not a hand-edited file: `yaml-flat-escape.extraiconics-attachmentSlot` in
`data/compat_rules.json` (class `yaml_flat_escape`, `action: {kind: flat_escape, props: AutoFlats,
wrap: TweakDBID}`). `macwall_admit.py --apply extra_iconics` and `macwall_reconcile.py --apply` run it
right after the zip member is staged, so the mod installs unmodified and a re-admit re-applies the
escape instead of reverting it. The rule matches nothing once a node is escaped, so applying it twice
changes nothing.

The whole transform, on each of the four nodes (lines 144/149/172/192 of the zip's file):

    -   !append
        $base: Prereqs.WeaponSlotHitPrereqCondition
        attachmentSlot: AttachmentSlots.WeaponLeft
->
    -   !append
        $base: Prereqs.WeaponSlotHitPrereqCondition
        $props: AutoFlats
        attachmentSlot: TweakDBID("AttachmentSlots.WeaponLeft")

Nothing else changes: the other 357 lines keep their bytes and the file keeps the CRLF line endings the
zip ships (the transform never reformats the mod's file). The former hand-edited recovery copy
(`ScyllaAndCharybdis.staged.yaml`) has been deleted — this rule is the record of the transform.

`tweak_lint` reports those four as benign `UNKNOWN:flat_without_rtti_property` (the flat exists; the
`gamedataHitPrereqCondition_Record` RTTI class does not declare it): TweakXL's ExtraFlats.yaml declares
`attachmentSlot` under `IPrereq`. **Do not** rename to `weaponAttachmentSlotID` — declined in
`data/compat_rules.json` (`rtti-property-alias.attachmentSlot`); TweakXL rejects that at boot
(4 `[ERROR] Unknown property`) even though raw RTTI and the linter alone accept it.
