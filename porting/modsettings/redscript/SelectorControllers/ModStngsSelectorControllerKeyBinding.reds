// @addField(SettingsSelectorControllerKeyBinding)
// protected let m_listeningForModSettingsInput: Bool;

@wrapMethod(SettingsSelectorControllerKeyBinding)
protected cb func OnKeyBindingEvent(e: ref<KeyBindingEvent>) -> Bool {
  if ModSettings.GetInstance().isActive {
    // if this.m_listeningForModSettingsInput {
    if this.IsListeningForInput() {
      // LogChannel(n"DEBUG", NameToString(e.keyName));
      // Pad keys never arrive here as themselves: the game's capture closure
      // rewrites 136-141 to IK_Escape and drops 142-155. The native detour
      // delivers the pad key as an IK_Escape carrier and hands it over here;
      // TakePendingCaptureKey also disarms the detour on any delivered event.
      let padKey: Int32 = ModSettings.TakePendingCaptureKey();
      if padKey != 0 {
        let value = this.m_SettingsEntry as ModConfigVarKeyBinding;
        if IsDefined(value) {
          value.SetValue(IntEnum<EInputKey>(padKey));
        };
        this.Refresh();
      } else if !this.IsCancel(e.keyName) {
        this.SetValue(e.keyName);
        this.Refresh();
      } else {
        this.Refresh();
      };
      // this.m_listeningForModSettingsInput = false;
      this.StopListeningForInput();
      inkWidgetRef.SetOpacity(this.m_editView, 0.00);
    }
    // no change
    // return true;
    return false;
  } else {
    return wrappedMethod(e);
  }
}

@wrapMethod(SettingsSelectorControllerKeyBinding)
protected cb func OnRelease(e: ref<inkPointerEvent>) -> Bool {
  if ModSettings.GetInstance().isActive {
    // LogChannel(n"DEBUG", NameToString(e.GetActionName().ToName()));
    if e.IsAction(n"click") {
      inkTextRef.SetLocalizedText(this.m_text, n"UI-Settings-ButtonMappings-Misc-KeyBind");
      inkWidgetRef.SetOpacity(this.m_editView, this.m_editOpacity);
      ModSettings.ArmPadCapture();
      this.ListenForInput();
      // this.m_listeningForModSettingsInput = true;
    } else {
      if e.IsAction(n"unequip_item") {
        this.ResetValue();
      }
    }
    // no change
    // return true;
  } else {
    return wrappedMethod(e);
  }
}

@wrapMethod(SettingsSelectorControllerKeyBinding)
public func Refresh() -> Void {
  if ModSettings.GetInstance().isActive {
    super.Refresh();
    // these are all fine
    let varName = this.m_SettingsEntry as ModConfigVarKeyBinding;
    if IsDefined(varName) {
      // Render the captured key directly. PrepareInputTag() resolves through the
      // /key_bindings input mapping, which mod settings actions are not part of,
      // so it produced blank rows on macOS. <Input key="IK_X"> renders the key
      // itself and works for both keyboard and gamepad keys.
      let keyName: CName = varName.GetValueName();
      let keyText: String = NameToString(keyName);
      if StrLen(keyText) == 0 || Equals(keyText, "None") || Equals(keyText, "IK_None") {
        inkTextRef.SetText(this.m_text, "Unbound");
      } else {
        inkTextRef.SetText(this.m_text, "<Input key=\"" + keyText + "\"></>");
      };
      this.TriggerActionFeedback();
    }
  } else {
    wrappedMethod();
  }
}

@wrapMethod(SettingsSelectorControllerKeyBinding)
private final func SetValue(key: CName) -> Void {
  if ModSettings.GetInstance().isActive {
    let value = this.m_SettingsEntry as ModConfigVarKeyBinding;
    if IsDefined(value) {
      value.SetValueName(key);
    }
  } else {
    wrappedMethod(key);
  }
}

// @wrapMethod(SettingsSelectorControllerKeyBinding)
// private final func ResetValue() -> Void {
//   if ModSettings.GetInstance().isActive {
//     this.GetVar().RestoreDefault()
//   } else {
//     this.GetVar().RestoreDefault();
//   }
// }