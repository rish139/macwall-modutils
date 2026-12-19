// #include "Addresses.hpp"
#include "ScriptData.hpp"
#include "ModSettings.hpp"
#include <Registrar.hpp>

#if defined(_WIN32) || defined(_WIN64)
// CScriptedDataEnvironment::~CScriptedDataEnvironment()
REGISTER_HOOK_HASH(void *, 3993832650, CScriptedDataEnvironment_dtor, ModSettings::CScriptedDataEnvironment *scriptData) {
  ModSettings::ModSettings::ProcessScriptData(scriptData);
  auto og = CScriptedDataEnvironment_dtor_Original(scriptData);
  return og;
}
#else
// macOS: Codeware's cooperative chain already owns the single detour at hash
// 3993832650 (1:0x1a51374), so RED4ext silently drops a second REGISTER_HOOK_HASH
// here and ProcessScriptData never runs. MacWall Gateway (loads after Mod
// Settings, before Codeware) now owns the destructor detour, chains it, and calls
// the exported modsettings_process_script_data() in ModSettings.cpp with the
// environment. Do not register the hash here: that would double-process the
// environment if RED4ext ever does chain us.
[[maybe_unused]] static void *CScriptedDataEnvironment_dtor(ModSettings::CScriptedDataEnvironment *scriptData) {
  ModSettings::ModSettings::ProcessScriptData(scriptData);
  return nullptr;
}
#endif
