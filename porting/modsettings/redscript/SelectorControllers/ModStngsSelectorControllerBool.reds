// Mod Settings Bool selector.
//
// The packed settingsSelectorBool widget points at this class, so this is the
// only place that can render a mod Bool row correctly. Two things differ from
// the game's own settings:
//   * the entry is a ModConfigVarBool, not a user::ConfigVarBool, so the native
//     SettingsSelectorControllerBool.Refresh path leaves the design placeholder
//     ("testtesttest...") in LabelText;
//   * the native OnInitialize may or may not bind the two click bodies, so we
//     install exactly one toggle callback per body ourselves.
public class ModStngsSelectorControllerBool extends SettingsSelectorControllerBool {
  protected cb func OnInitialize() -> Bool {
    super.OnInitialize();

    // Native SettingsSelectorControllerBool may already register OnLeft/OnRight
    // on m_offStateBody/m_onStateBody. Unregister the known native targets first
    // so the click can never toggle twice, then install our own handler.
    if inkWidgetRef.IsValid(this.m_offStateBody) {
      inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnLeft");
      inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnRight");
      // The engine keeps every registration and the list re-initialises row widgets
      // as categories change, so registering again stacked handlers: one click then
      // toggled ~10 times (traced 2026-12-17). Unregister first: exactly one handler.
      inkWidgetRef.UnregisterFromCallback(this.m_offStateBody, n"OnRelease", this, n"OnModBoolOff");
      inkWidgetRef.RegisterToCallback(this.m_offStateBody, n"OnRelease", this, n"OnModBoolOff");
    };
    if inkWidgetRef.IsValid(this.m_onStateBody) {
      inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnLeft");
      inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnRight");
      // The engine keeps every registration and the list re-initialises row widgets
      // as categories change, so registering again stacked handlers: one click then
      // toggled ~10 times (traced 2026-12-17). Unregister first: exactly one handler.
      inkWidgetRef.UnregisterFromCallback(this.m_onStateBody, n"OnRelease", this, n"OnModBoolOn");
      inkWidgetRef.RegisterToCallback(this.m_onStateBody, n"OnRelease", this, n"OnModBoolOn");
    };

    // DIAGNOSTIC (remove once Bool rows are confirmed): shows whether the
    // clickable bodies actually bound in the packed widget.
    ModSettings.MacLog("bool init " + NameToString(this.GetClassName()));
    return true;
  }

  public func Setup(entry: ref<ConfigVar>, isPreGame: Bool) -> Void {
    super.Setup(entry, isPreGame);
    // pregame must not turn a mod row into a read-only row: keybind rows are
    // editable in the main menu and Bool rows must behave the same way.
    this.SetInteractive(true);
    if inkWidgetRef.IsValid(this.m_offStateBody) {
      inkWidgetRef.SetInteractive(this.m_offStateBody, true);
    };
    if inkWidgetRef.IsValid(this.m_onStateBody) {
      inkWidgetRef.SetInteractive(this.m_onStateBody, true);
    };
    this.Refresh();
  }

  public func Refresh() -> Void {
    super.Refresh();
    if !ModSettings.GetInstance().isActive {
      return;
    };
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if !IsDefined(value) {
      return;
    };
    this.RefreshModLabel();
    this.RefreshModValue(value);
  }

  // Same label/modified-flag logic as the SettingsSelectorController.Refresh
  // wrap in Extensions/SettingsSelectorControllers.reds. It has to be repeated
  // here because the native Bool Refresh does not call the script base Refresh.
  private func RefreshModLabel() -> Void {
    let i: Int32;
    let languageProvider: ref<inkLanguageOverrideProvider>;
    let modifiedSymbol: String;
    let text: String;
    let updatePolicy: ConfigVarUpdatePolicy;
    let wasModified: Bool;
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
    updatePolicy = this.m_SettingsEntry.GetUpdatePolicy();
    if Equals(text, "") {
      text = NameToString(this.m_SettingsEntry.GetDisplayName());
    };
    if Equals(updatePolicy, ConfigVarUpdatePolicy.ConfirmationRequired) {
      modifiedSymbol = "*";
      wasModified = this.m_SettingsEntry.HasRequestedValue();
    } else {
      if Equals(updatePolicy, ConfigVarUpdatePolicy.RestartRequired) || Equals(updatePolicy, ConfigVarUpdatePolicy.LoadLastCheckpointRequired) {
        modifiedSymbol = "!";
        wasModified = this.m_SettingsEntry.HasRequestedValue() || this.m_SettingsEntry.WasModifiedSinceLastSave();
      } else {
        modifiedSymbol = "";
        wasModified = false;
      };
    };
    languageProvider = inkWidgetRef.GetUserData(this.m_LabelText, n"inkLanguageOverrideProvider") as inkLanguageOverrideProvider;
    if IsDefined(languageProvider) {
      languageProvider.SetLanguage(scnDialogLineLanguage.Origin);
    };
    inkTextRef.UpdateLanguageResources(this.m_LabelText, false);
    inkTextRef.SetText(this.m_LabelText, text);
    inkWidgetRef.SetVisible(this.m_ModifiedFlag, wasModified);
    inkTextRef.SetText(this.m_ModifiedFlag, modifiedSymbol);

  }

  private func RefreshModValue(value: ref<ModConfigVarBool>) -> Void {
    inkWidgetRef.SetVisible(this.m_onState, value.GetValue());
    inkWidgetRef.SetVisible(this.m_offState, !value.GetValue());

    // Do not gate mod rows on the native disabled bit unless the row was
    // genuinely disabled. The previous code called SetEnabled(false) here and
    // that is what left an otherwise valid row unclickable.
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

  private func ToggleModValue() -> Void {
    let value: ref<ModConfigVarBool> = this.m_SettingsEntry as ModConfigVarBool;
    if IsDefined(value) {
      value.Toggle();
      this.Refresh();
      // DIAGNOSTIC (remove once Bool rows are confirmed).
      ModSettings.MacLog("bool toggle " + NameToString(this.m_SettingsEntry.GetName()) + " -> " + ToString(value.GetValue()));
    };
  }

  protected cb func OnModBoolOff(e: ref<inkPointerEvent>) -> Bool {
    // Only a real click toggles. On macOS one mouse release reaches this
    // handler once per action bound to the button (~20: click, select,
    // use_item, buy_perk, ...; traced 2026-12-17), so an unfiltered handler
    // toggled ~20 times per click. The game's own UI checks the action too.
    if !e.IsAction(n"click") {
      return false;
    };
    if ModSettings.GetInstance().isActive {
      this.ToggleModValue();
      return true;
    };
    return false;
  }

  protected cb func OnModBoolOn(e: ref<inkPointerEvent>) -> Bool {
    // Only a real click toggles. On macOS one mouse release reaches this
    // handler once per action bound to the button (~20: click, select,
    // use_item, buy_perk, ...; traced 2026-12-17), so an unfiltered handler
    // toggled ~20 times per click. The game's own UI checks the action too.
    if !e.IsAction(n"click") {
      return false;
    };
    if ModSettings.GetInstance().isActive {
      this.ToggleModValue();
      return true;
    };
    return false;
  }
}
