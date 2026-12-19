module ModSettingsModule

// Generated on Windows from src/redscript/Module.reds.in (Mod Settings 0.2.30).
// Mods gate their listener registration on @if(ModuleExists("ModSettingsModule")):
// without this file Dark Future, Trigger Mode Control and They Will Remember
// compile their "Mod Settings not installed" branch and never receive changes.

public func GetVersionString() -> String {
  return "v0.2.30";
}

public func GetVersion() -> Int32 {
  return 0 * 10000 + 2 * 100 + 30;
}
