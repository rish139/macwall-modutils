#pragma once

// The plugin's deps/red4ext.sdk submodule is an empty checkout in this tree. In
// the author's SDK, userSettingsVar.hpp is the hand-written companion to the
// generated user::SettingsVar. Pull in the SDK first (the generated header
// includes IScriptable.hpp during a cycle that CProperty.hpp cannot handle when
// it is the first header) and then forward to the generated layout.
#include <RED4ext/RED4ext.hpp>
#include <RED4ext/Scripting/Natives/Generated/user/SettingsVar.hpp>
