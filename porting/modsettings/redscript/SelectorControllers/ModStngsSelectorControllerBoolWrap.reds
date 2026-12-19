// The packed settingsSelectorBool widget uses the game's
// SettingsSelectorControllerBool: tools/ModStngs.1sc replaces the custom
// ModStngsSelectorControllerBool controller name before packing. So this wrap
// is the live path for mod Bool rows. The native Refresh expects a
// user::ConfigVarBool and paints the design placeholder ("testtesttest...")
// for our ModConfigVarBool, so render the label, value and interactivity here.

@addMethod(SettingsSelectorControllerBool)
private func ModBoolLabelText() -> String {
  let text: String;
  let i: Int32;
  let size: Int32 = this.m_SettingsEntry.GetDisplayNameKeysSize();
  if size > 0 {
    text = NameToString(this.m_SettingsEntry.GetDisplayName());
    i = 0;
    while i < size {
      text = StrReplace(text, "%", GetLocalizedTextByKey(this.m_SettingsEntry.GetDisplayNameKey(i)));
      i += 1;
    };
  } else {
    text = GetLocalizedTextByKey(this.m_SettingsEntry.GetDisplayName());
  };
  if Equals(text, "") {
    text = NameToString(this.m_SettingsEntry.GetDisplayName());
  };
  return text;
}

@addMethod(SettingsSelectorControllerBool)
private func RefreshModBoolRow() -> Void {
  let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
  if !IsDefined(value) {
    return;
  };

  let languageProvider: ref<inkLanguageOverrideProvider> = inkWidgetRef.GetUserData(this.m_LabelText, n"inkLanguageOverrideProvider") as inkLanguageOverrideProvider;
  if IsDefined(languageProvider) {
    languageProvider.SetLanguage(scnDialogLineLanguage.Origin);
  };
  inkTextRef.UpdateLanguageResources(this.m_LabelText, false);
  inkTextRef.SetText(this.m_LabelText, this.ModBoolLabelText());

  let updatePolicy: ConfigVarUpdatePolicy = this.m_SettingsEntry.GetUpdatePolicy();
  let wasModified: Bool = false;
  let modifiedSymbol: String = "";
  if Equals(updatePolicy, ConfigVarUpdatePolicy.ConfirmationRequired) {
    modifiedSymbol = "*";
    wasModified = this.m_SettingsEntry.HasRequestedValue();
  } else {
    if Equals(updatePolicy, ConfigVarUpdatePolicy.RestartRequired) || Equals(updatePolicy, ConfigVarUpdatePolicy.LoadLastCheckpointRequired) {
      modifiedSymbol = "!";
      wasModified = this.m_SettingsEntry.HasRequestedValue() || this.m_SettingsEntry.WasModifiedSinceLastSave();
    };
  };
  inkWidgetRef.SetVisible(this.m_ModifiedFlag, wasModified);
  inkTextRef.SetText(this.m_ModifiedFlag, modifiedSymbol);

  inkWidgetRef.SetVisible(this.m_onState, value.GetValue());
  inkWidgetRef.SetVisible(this.m_offState, !value.GetValue());

  // Keybind rows are editable before a save is loaded; mod Bool rows must be
  // too. Force the row and its two button bodies interactive, and only leave a
  // controller disabled if the setting really is disabled.
  this.SetInteractive(true);
  if !this.m_SettingsEntry.IsDisabled() {
    let onCtrl: ref<inkButtonController> = inkWidgetRef.GetControllerByType(this.m_onStateBody, n"inkButtonController") as inkButtonController;
    if IsDefined(onCtrl) {
      onCtrl.SetEnabled(true);
    };
    let offCtrl: ref<inkButtonController> = inkWidgetRef.GetControllerByType(this.m_offStateBody, n"inkButtonController") as inkButtonController;
    if IsDefined(offCtrl) {
      offCtrl.SetEnabled(true);
    };
  };
}

@addMethod(SettingsSelectorControllerBool)
private func ModBoolTrace(where: String, value: ref<ModConfigVarBool>, before: Bool) -> Void {
  ModSettings.MacLog("bool " + where + " " + NameToString(value.GetName()) + " " + ToString(before) + " -> " + ToString(value.GetValue()));
}

@wrapMethod(SettingsSelectorControllerBool)
protected cb func OnInitialize() -> Bool {
  let result: Bool = wrappedMethod();
  // The native controller may already register OnLeft/OnRight on the two
  // bodies. Remove those first so one click cannot toggle twice, then install
  // our own handlers.
  if inkWidgetRef.IsValid(this.m_offStateBody) {
    inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnLeft");
    inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnRight");
    inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnModBoolOff");
    inkWidgetRef.RegisterToCallback(this.m_offStateBody, n"OnRelease", this, n"OnModBoolOff");
  };
  if inkWidgetRef.IsValid(this.m_onStateBody) {
    inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnLeft");
    inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnRight");
    inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnModBoolOn");
    inkWidgetRef.RegisterToCallback(this.m_onStateBody, n"OnRelease", this, n"OnModBoolOn");
  };
  return result;
}

@wrapMethod(SettingsSelectorControllerBool)
public func Refresh() -> Void {
  if ModSettings.GetInstance().isActive {
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if IsDefined(value) {
      this.RefreshModBoolRow();
      return;
    };
  };
  wrappedMethod();
}

@wrapMethod(SettingsSelectorControllerBool)
private func AcceptValue(forward: Bool) -> Void {
  if ModSettings.GetInstance().isActive {
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if IsDefined(value) {
      let before: Bool = value.GetValue();
      value.Toggle();
      this.ModBoolTrace("AcceptValue", value, before);
      this.Refresh();
      return;
    };
  };
  wrappedMethod(forward);
}

@wrapMethod(SettingsSelectorController)
public func Setup(entry: ref<ConfigVar>, isPreGame: Bool) -> Void {
  wrappedMethod(entry, isPreGame);
  if ModSettings.GetInstance().isActive {
    if IsDefined(entry as ModConfigVarBool) {
      this.Refresh();
    };
  };
}

// Body click handlers. They toggle the mod var and repaint once.
@addMethod(SettingsSelectorControllerBool)
protected cb func OnModBoolOff(e: ref<inkPointerEvent>) -> Bool {
    // Only a real click toggles. On macOS one mouse release reaches this
    // handler once per action bound to the button (~20: click, select,
    // use_item, buy_perk, ...; traced 2026-12-17), so an unfiltered handler
    // toggled ~20 times per click. The game's own UI checks the action too.
    if !e.IsAction(n"click") {
      return false;
    };
  if ModSettings.GetInstance().isActive {
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if IsDefined(value) {
      let before: Bool = value.GetValue();
      value.Toggle();
      this.ModBoolTrace("OffBody", value, before);
      this.Refresh();
      return true;
    };
  };
  return false;
}

@addMethod(SettingsSelectorControllerBool)
protected cb func OnModBoolOn(e: ref<inkPointerEvent>) -> Bool {
    // Only a real click toggles. On macOS one mouse release reaches this
    // handler once per action bound to the button (~20: click, select,
    // use_item, buy_perk, ...; traced 2026-12-17), so an unfiltered handler
    // toggled ~20 times per click. The game's own UI checks the action too.
    if !e.IsAction(n"click") {
      return false;
    };
  if ModSettings.GetInstance().isActive {
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if IsDefined(value) {
      let before: Bool = value.GetValue();
      value.Toggle();
      this.ModBoolTrace("OnBody", value, before);
      this.Refresh();
      return true;
    };
  };
  return false;
}
