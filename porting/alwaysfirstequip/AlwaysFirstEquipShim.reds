// macOS modkit compatibility shim for Always First Equip 2.2.3 on game 2.5.0.
// alwaysFirstEquip.reds:1023 calls TryConsumeNeedFirstEquipDualWield, which neither the mod nor
// the 2.5.0 game scripts define, so scc fails with UNRESOLVED_METHOD. Returning false keeps the
// normal first-equip path (first draw, repeat roll, cooldown) and only drops the forced
// first-equip animation when a dual-wield pair forms. Analysis: out/infra/afe_shim.report.md.
// Remove this file if a later Always First Equip version defines the method itself.
@addMethod(EquipmentBaseTransition)
protected final const func TryConsumeNeedFirstEquipDualWield(scriptInterface: ref<StateGameScriptInterface>) -> Bool {
  return false;
}
