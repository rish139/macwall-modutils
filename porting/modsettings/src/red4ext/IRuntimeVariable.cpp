#include "IRuntimeVariable.hpp"
#include "ScriptDefinitions/ScriptProperty.hpp"

#include <algorithm>
#include <cctype>
#include <string>

namespace ModSettings {

namespace {

std::string Lower(std::string value) {
  std::transform(value.begin(), value.end(), value.begin(),
                 [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
  return value;
}

// A property attribute is a CString; accept the spellings a mod author is
// likely to use rather than requiring a numeric 0/1.
bool ReadBoolAttribute(const CScriptedDataProperty *prop, const RED4ext::CName &name, bool fallback) {
  auto value = prop->attributes.Get(name);
  if (!value || !value->c_str())
    return fallback;

  const auto text = Lower(value->c_str());
  if (text == "true" || text == "1" || text == "yes" || text == "on" || text == "visible")
    return true;
  if (text == "false" || text == "0" || text == "no" || text == "off" || text == "hidden")
    return false;
  return fallback;
}

bool ReadUpdatePolicyAttribute(const CScriptedDataProperty *prop, RED4ext::user::EConfigVarUpdatePolicy *policy) {
  auto value = prop->attributes.Get("ModSettings.updatePolicy");
  if (!value || !value->c_str())
    return false;

  const auto text = Lower(value->c_str());
  if (text == "0" || text == "disabled")
    *policy = RED4ext::user::EConfigVarUpdatePolicy::Disabled;
  else if (text == "1" || text == "immediately")
    *policy = RED4ext::user::EConfigVarUpdatePolicy::Immediately;
  else if (text == "2" || text == "confirmationrequired")
    *policy = RED4ext::user::EConfigVarUpdatePolicy::ConfirmationRequired;
  else if (text == "3" || text == "restartrequired")
    *policy = RED4ext::user::EConfigVarUpdatePolicy::RestartRequired;
  else if (text == "4" || text == "loadlastcheckpointrequired")
    *policy = RED4ext::user::EConfigVarUpdatePolicy::LoadLastCheckpointRequired;
  else
    return false;
  return true;
}

} // namespace

IRuntimeVariable::IRuntimeVariable() {
  // Epic 2.5: bit 0 answers both IsInPreGame and IsInGame; setting it once is
  // correct. The remaining bits follow the disassembled game handlers:
  // IsVisible (1:0x4c2ca0c) reads bit 2, IsDisabled (1:0x4c2ca30) reads bit 11.
  // Mod variables are enabled and visible unless the property explicitly opts
  // out (see the attribute pass below).
  bitfield.isInPreGame = true;
  bitfield.isVisible = true;
  bitfield.isInitialized = true;
  bitfield.isDisabled = false;
  bitfield.canBeRestoredToDefault = true;
}

IRuntimeVariable::IRuntimeVariable(CScriptedDataProperty* prop) : IRuntimeVariable() {
  this->updatePolicy = user::EConfigVarUpdatePolicy::ConfirmationRequired;
  this->name = prop->name;

  // Defaults are enabled/visible. Only an explicit @runtimeProperty lets a mod
  // hide or disable a row; "ModSettings.visibility" is accepted as an alias for
  // ModSettings.isVisible. updatePolicy Disabled also disables the row.
  bitfield.isVisible = ReadBoolAttribute(prop, "ModSettings.isVisible", true);
  if (prop->attributes.Get("ModSettings.visibility"))
    bitfield.isVisible = ReadBoolAttribute(prop, "ModSettings.visibility", true);
  bitfield.isDisabled = ReadBoolAttribute(prop, "ModSettings.isDisabled", false);

  user::EConfigVarUpdatePolicy updatePolicy;
  if (ReadUpdatePolicyAttribute(prop, &updatePolicy)) {
    this->updatePolicy = updatePolicy;
    if (updatePolicy == user::EConfigVarUpdatePolicy::Disabled)
      bitfield.isDisabled = true;
  }

  prop->ReadProperty("ModSettings.mod", &this->modName);
  prop->ReadProperty("ModSettings.displayName", &this->displayName, this->name);
  prop->ReadProperty("ModSettings.description", &this->description);
  prop->ReadProperty<uint32_t>("ModSettings.order", &this->order, (uint32_t)-1);
  this->className = prop->parent->name;
  
  char str[0x200];
  // std::sprintf(str, "/mods/%s/%s", prop->parent->name.ToString(), this->name.ToString());
  std::sprintf(str, "/mods/%s/%s", this->modName.ToString(), prop->parent->name.ToString());
  this->groupPath = CNamePool::Add(str);

}

IRuntimeVariable::IRuntimeVariable(CName modName, CName className, CName propertyName, CName displayName, CName description, uint32_t order) : IRuntimeVariable() {
  this->modName = modName;
  this->className = className;
  this->updatePolicy = user::EConfigVarUpdatePolicy::ConfirmationRequired;
  this->name = propertyName;
  this->displayName = displayName;
  char str[0x200];
  std::sprintf(str, "/mods/%s/%s", modName.ToString(), className.ToString());
  // std::sprintf(str, "/mods/%s/%s", className.ToString(), propertyName.ToString());
  this->groupPath = CNamePool::Add(str);
  this->description = description;
  this->order = order;
}

}