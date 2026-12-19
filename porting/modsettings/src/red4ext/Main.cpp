#include "RED4ext/RTTISystem.hpp"
#include "Utils.hpp"
#include <RED4ext/Common.hpp>
#if defined(_WIN32) || defined(_WIN64)
#include <Windows.h>
#endif
#include <stdio.h>


#include "ModSettings.hpp"

#include <RedLib.hpp>
#include <ArchiveXL.hpp>
#include <Registrar.hpp>
#include <CyberpunkMod.hpp>
#include <CNames.hpp>

namespace ModSettings {
const RED4ext::Sdk *sdk;
RED4ext::PluginHandle pluginHandle;
} // namespace ModSettings

#if defined(_WIN32) || defined(_WIN64)
BOOL WINAPI DllMain(HINSTANCE hinstDLL, DWORD fdwReason, LPVOID lpvReserved) {
  switch (fdwReason) {
  case DLL_PROCESS_ATTACH:
    ModSettings::ModSettings::GetInstance();
    break;
  }
  return true;
}
#else
// macOS has no DllMain. Do not touch the singleton from a dylib constructor:
// it runs before RED4ext/game refcounting is initialized and the temporary
// Handle destructor faults. Main(Load) touches it once the loader is ready.
#endif

RED4EXT_C_EXPORT bool RED4EXT_CALL Main(RED4ext::PluginHandle aHandle, RED4ext::EMainReason aReason,
                                        const RED4ext::Sdk *aSdk) {
  switch (aReason) {
  case RED4ext::EMainReason::Load: {
    ModSettings::sdk = aSdk;
    ModSettings::pluginHandle = aHandle;

    aSdk->logger->Info(aHandle, "Starting up Mod Settings " MOD_VERSION_STR);
    auto ptr = GetModuleHandle(nullptr);
    aSdk->logger->InfoF(aHandle, "Base address: %p", ptr);

    // Files from releases that installed outside the plugin folder. Only remove
    // them when this release's own copies are present (a mod manager that moved
    // ours there would otherwise lose the menu), and never throw out of Load on
    // a locked or read-only file: RED4ext does not catch it.
    // GetModuleFileNameW(aHandle, ...) had no reliable dylib equivalent: the
    // RED4ext handle is not a Mach-O image. dladdr on this plugin's own symbol
    // gives the dylib path on macOS.
    auto pluginDir = Utils::GetPluginDir();
    auto RemoveLegacy = [&](const std::filesystem::path &path, const std::filesystem::path &replacement) {
      std::error_code ec;
      if (!std::filesystem::exists(path, ec))
        return;
      if (!std::filesystem::exists(pluginDir / replacement, ec)) {
        aSdk->logger->WarnF(aHandle, "Keeping %s: %s is missing from the plugin folder", path.string().c_str(),
                            replacement.string().c_str());
        return;
      }
      aSdk->logger->InfoF(aHandle, "Deleting old %s", path.string().c_str());
      std::filesystem::remove_all(path, ec);
      if (ec)
        aSdk->logger->WarnF(aHandle, "Could not delete %s: %s", path.string().c_str(), ec.message().c_str());
    };
    auto modArchives = Utils::GetRootDir() / "archive" / "pc" / "mod";
    RemoveLegacy(Utils::GetRootDir() / "r6" / "scripts" / "mod_settings", "packed.reds");
    RemoveLegacy(modArchives / "ModSettings.archive", "ModSettings.archive");
    RemoveLegacy(modArchives / "ModSettings.archive.xl", "ModSettings.archive.xl");
    RemoveLegacy(modArchives / "ModSettings.xl", "ModSettings.archive.xl");

    Red::TypeInfoRegistrar::RegisterDiscovered();

#if defined(_WIN32) || defined(_WIN64)
    for (auto script : {L"packed.reds", L"module.reds"}) {
      if (!aSdk->scripts->Add(aHandle, script))
        aSdk->logger->ErrorF(aHandle, "Could not register %ls with redscript; the menu will be missing", script);
    }
#else
    // macOS: RED4ext 1.29.1 leaves Global_ExecuteProcess unhooked, so Add()
    // queues paths that nothing compiles. The redscript is compiled into
    // r6/cache/modded/final.redscripts with engine/tools/scc instead.
    aSdk->logger->Info(aHandle, "macOS: redscript is loaded from the modded script cache (scc)");
#endif
#if defined(_WIN32) || defined(_WIN64)
    if (!ArchiveXL::RegisterArchive(aHandle, "ModSettings.archive"))
      aSdk->logger->Error(aHandle, "Could not register ModSettings.archive (is ArchiveXL installed and the file present "
                                   "in the plugin folder?); the menu will be missing or blank");
#else
    // macOS: ArchiveXL's Mod group mounts archive/Mac/mod (the EquipmentEx
    // path). Calling RegisterArchive here traps during post-load on 2.5, so
    // the archive is loaded from archive/Mac/mod instead.
#endif
    aSdk->logger->Info(aHandle, "Attaching hooks");
    ModModuleFactory::GetInstance().Load(aSdk, aHandle);
    aSdk->logger->Info(aHandle, "Mod Settings loaded");
    // Engine::RTTIRegistrar::RegisterPending();

    break;
  }
  case RED4ext::EMainReason::Unload: {
    aSdk->logger->Info(aHandle, "Shutting down");
    ModModuleFactory::GetInstance().Unload(aSdk, aHandle);
    break;
  }
  }

  return true;
}

RED4EXT_C_EXPORT void RED4EXT_CALL Query(RED4ext::PluginInfo *aInfo) {
  aInfo->name = L"Mod Settings";
  aInfo->author = L"Jack Humbert";
  aInfo->version = RED4EXT_SEMVER(MOD_VERSION_MAJOR, MOD_VERSION_MINOR, MOD_VERSION_PATCH);
  // aInfo->runtime = RED4EXT_RUNTIME_LATEST;
  aInfo->runtime = RED4EXT_RUNTIME_INDEPENDENT;
  aInfo->sdk = RED4EXT_SDK_LATEST;
}

RED4EXT_C_EXPORT uint32_t RED4EXT_CALL Supports() { return RED4EXT_API_VERSION_LATEST; }
