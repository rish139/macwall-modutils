// MacWall Observer: a measure-only Metal pass profiler and light frame telemetry plugin
// for Epic 2.5 macOS. It is an observer: it measures and logs, it has no optimization code, and
// two future directions are kept open (an optimizer mode in this plugin, or a separate optimizer
// plugin built on what it measures); neither is designed, decided or scheduled.
//
// v0.5.0 measures and, unless an opt-in key in the ini is set, never changes what the game renders: no load/store changes, no
// skipped work, no pipeline edits. The always-on path is one completed handler per
// command buffer (GPUStartTime/GPUEndTime into a fixed ring) and a timestamp per
// present; a profile capture of the next profile_frames frames is armed by creating
// profile.request next to the dylib (or profile_on_start = true) and costs nothing
// outside the capture. The plugin checks the game image UUID before attaching
// anything, so it can never swizzle an unexpected game build.
//
// Structure follows porting/macwall_gateway/src/Main.cpp: RED4ext v1 entry point
// (Main/Query/Supports), UUID gate, ini next to the dylib, logging through the
// RED4ext logger mirrored to stdout as "[mwobs] ...".

#include "Perf.hpp"

#include <RED4ext/Common.hpp>
#include <RED4ext/Api/ApiVersion.hpp>
#include <RED4ext/Api/v1/EMainReason.hpp>
#include <RED4ext/Api/v1/PluginHandle.hpp>
#include <RED4ext/Api/v1/PluginInfo.hpp>
#include <RED4ext/Api/v1/Runtime.hpp>
#include <RED4ext/Api/v1/Sdk.hpp>
#include <RED4ext/Api/v1/SemVer.hpp>
#include <RED4ext/Api/v1/Version.hpp>

#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>

#include <cctype>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>

namespace
{
RED4ext::v1::Logger* g_logger = nullptr;
RED4ext::v1::PluginHandle g_handle = nullptr;
const RED4ext::v1::Sdk* g_sdk = nullptr;

std::string g_pluginDir = ".";
mwobs::Config g_config;

constexpr uint8_t kExpectedUuid[16] = {0xC2, 0xBD, 0xBD, 0x51, 0x5F, 0x20, 0x3C, 0x93,
                                       0xBB, 0xC2, 0x8A, 0x0A, 0x3C, 0x7D, 0x36, 0xD6};

// RED4ext names a plugin's log file from the dylib stem but RotateLogs prunes logs
// against the lowercased display name, so the file can be deleted on startup. Mirror
// every plugin log line to stdout/stderr as well, with this plugin's [mwobs] prefix.
void LogMessage(RED4ext::v1::Logger* aLogger, RED4ext::v1::PluginHandle aHandle, bool aError, const char* aFormat,
                va_list aArgs)
{
    char buffer[2048];
    std::vsnprintf(buffer, sizeof(buffer), aFormat, aArgs);

    if (aLogger)
    {
        if (aError)
            aLogger->Error(aHandle, buffer);
        else
            aLogger->Info(aHandle, buffer);
    }

    FILE* out = aError ? stderr : stdout;
    std::fprintf(out, "[mwobs] %s\n", buffer);
    std::fflush(out);
}

const mach_header_64* GameImageHeader()
{
    const uint32_t count = _dyld_image_count();
    for (uint32_t i = 0; i < count; ++i)
    {
        const auto* header = reinterpret_cast<const mach_header_64*>(_dyld_get_image_header(i));
        if (header && header->magic == MH_MAGIC_64 && header->filetype == MH_EXECUTE)
            return header;
    }
    return nullptr;
}

bool ReadImageUuid(const mach_header_64* aHeader, uint8_t aOut[16])
{
    if (!aHeader)
        return false;

    const auto* cursor = reinterpret_cast<const uint8_t*>(aHeader) + sizeof(mach_header_64);
    const auto* end = cursor + aHeader->sizeofcmds;

    for (uint32_t i = 0; i < aHeader->ncmds; ++i)
    {
        if (cursor > end || static_cast<size_t>(end - cursor) < sizeof(load_command))
            return false;

        const auto* command = reinterpret_cast<const load_command*>(cursor);
        if (command->cmdsize < sizeof(load_command) || command->cmdsize > static_cast<size_t>(end - cursor))
            return false;

        if (command->cmd == LC_UUID)
        {
            if (command->cmdsize < sizeof(uuid_command))
                return false;

            std::memcpy(aOut, reinterpret_cast<const uuid_command*>(command)->uuid, 16);
            return true;
        }

        cursor += command->cmdsize;
    }

    return false;
}

std::string FormatUuid(const uint8_t aUuid[16])
{
    char buffer[37];
    std::snprintf(buffer, sizeof(buffer),
                  "%02X%02X%02X%02X-%02X%02X-%02X%02X-%02X%02X-%02X%02X%02X%02X%02X%02X", aUuid[0], aUuid[1],
                  aUuid[2], aUuid[3], aUuid[4], aUuid[5], aUuid[6], aUuid[7], aUuid[8], aUuid[9], aUuid[10],
                  aUuid[11], aUuid[12], aUuid[13], aUuid[14], aUuid[15]);
    return buffer;
}

std::string Trim(const std::string& aValue)
{
    const auto first = aValue.find_first_not_of(" \t\r\n");
    if (first == std::string::npos)
        return {};

    const auto last = aValue.find_last_not_of(" \t\r\n");
    return aValue.substr(first, last - first + 1);
}

std::string Lower(std::string aValue)
{
    for (auto& c : aValue)
        c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return aValue;
}

bool ParseBool(const std::string& aValue, bool& aOut)
{
    const auto normalized = Lower(aValue);
    if (normalized == "true" || normalized == "1" || normalized == "yes" || normalized == "on")
    {
        aOut = true;
        return true;
    }
    if (normalized == "false" || normalized == "0" || normalized == "no" || normalized == "off")
    {
        aOut = false;
        return true;
    }
    return false;
}

std::string ConfigPath()
{
    Dl_info info{};
    if (dladdr(reinterpret_cast<void*>(&GameImageHeader), &info) && info.dli_fname)
    {
        std::string path(info.dli_fname);
        const auto slash = path.find_last_of('/');
        if (slash == std::string::npos)
            return "macwall_observer.ini";
        return path.substr(0, slash + 1) + "macwall_observer.ini";
    }

    return "macwall_observer.ini";
}

std::string DirectoryOf(const char* aFile)
{
    if (!aFile)
        return ".";
    std::string path(aFile);
    const auto slash = path.find_last_of('/');
    if (slash == std::string::npos)
        return ".";
    if (slash == 0)
        return "/";
    return path.substr(0, slash);
}

bool ApplyConfig(const std::string& aPath, mwobs::Config& aConfig, bool& aInvalidProfileFrames)
{
    std::ifstream input(aPath);
    if (!input)
        return false;

    std::string line;
    while (std::getline(input, line))
    {
        const auto comment = line.find('#');
        if (comment != std::string::npos)
            line.erase(comment);

        const auto equals = line.find('=');
        if (equals == std::string::npos)
            continue;

        const auto key = Lower(Trim(line.substr(0, equals)));
        const auto value = Trim(line.substr(equals + 1));

        if (key == "enabled")
        {
            bool parsed = true;
            if (ParseBool(value, parsed))
                aConfig.enabled = parsed;
        }
        else if (key == "telemetry")
        {
            bool parsed = true;
            if (ParseBool(value, parsed))
                aConfig.telemetry = parsed;
        }
        else if (key == "fg_motion_from_scaler")
        {
            bool parsed = false;
            if (ParseBool(value, parsed))
                aConfig.fgMotionFromScaler = parsed;
        }
        else if (key == "profile_on_start")
        {
            bool parsed = false;
            if (ParseBool(value, parsed))
                aConfig.profileOnStart = parsed;
        }
        else if (key == "profile_frames")
        {
            char* end = nullptr;
            const long parsed = std::strtol(value.c_str(), &end, 10);
            if (end != value.c_str() && *end == '\0' && parsed >= 1 && parsed <= 600)
                aConfig.profileFrames = static_cast<int>(parsed);
            else
                aInvalidProfileFrames = true;
        }
    }

    return true;
}

} // namespace

namespace mwobs
{

void SetPluginDir(const std::string& aDir)
{
    g_pluginDir = aDir;
}

const std::string& PluginDir()
{
    return g_pluginDir;
}

void SetConfig(const Config& aConfig)
{
    g_config = aConfig;
}

const Config& GetConfig()
{
    return g_config;
}

void Log(const char* aFormat, ...)
{
    va_list args;
    va_start(args, aFormat);
    LogMessage(g_logger, g_handle, false, aFormat, args);
    va_end(args);
}

void Warn(const char* aFormat, ...)
{
    va_list args;
    va_start(args, aFormat);
    LogMessage(g_logger, g_handle, true, aFormat, args);
    va_end(args);
}

} // namespace mwobs

RED4EXT_C_EXPORT bool RED4EXT_CALL Main(RED4ext::v1::PluginHandle aHandle, RED4ext::v1::EMainReason aReason,
                                        const RED4ext::v1::Sdk* aSdk)
{
    if (!aSdk)
        return false;

    switch (aReason)
    {
    case RED4ext::v1::EMainReason::Load:
    {
        g_handle = aHandle;
        g_logger = aSdk->logger;

        mwobs::Log("MacWall Observer v0.5.0: loading (expected game uuid %s)", mwobs::kGameUuidText);

        const auto* header = GameImageHeader();
        if (!header)
        {
            mwobs::Warn("game MH_EXECUTE image header not found");
            return false;
        }

        uint8_t uuid[16]{};
        if (!ReadImageUuid(header, uuid))
        {
            mwobs::Warn("game image has no readable LC_UUID; refusing to attach anything");
            return true;
        }

        const auto actualUuid = FormatUuid(uuid);
        if (std::memcmp(uuid, kExpectedUuid, sizeof(uuid)) != 0)
        {
            mwobs::Warn("game uuid=%s does not match expected uuid=%s; refusing to attach anything",
                         actualUuid.c_str(), mwobs::kGameUuidText);
            return true;
        }

        mwobs::Log("game uuid=%s (base=%p)", actualUuid.c_str(), reinterpret_cast<void*>(const_cast<mach_header_64*>(header)));

        Dl_info selfInfo{};
        if (dladdr(reinterpret_cast<void*>(&GameImageHeader), &selfInfo) && selfInfo.dli_fname)
            mwobs::SetPluginDir(DirectoryOf(selfInfo.dli_fname));

        mwobs::Config config;
        bool invalidProfileFrames = false;
        const auto configPath = ConfigPath();
        const bool configFound = ApplyConfig(configPath, config, invalidProfileFrames);
        mwobs::SetConfig(config);

        mwobs::Log("config %s: %s (enabled=%s telemetry=%s profile_frames=%d profile_on_start=%s "
                    "fg_motion_from_scaler=%s%s)",
                    configPath.c_str(), configFound ? "loaded" : "not present, defaults used",
                    config.enabled ? "true" : "false", config.telemetry ? "true" : "false", config.profileFrames,
                    config.profileOnStart ? "true" : "false", config.fgMotionFromScaler ? "true" : "false",
                    invalidProfileFrames ? "; invalid profile_frames ignored, default kept" : "");

        if (!config.enabled)
        {
            mwobs::Log("disabled by config (enabled = false); attaching nothing");
            break;
        }

        g_sdk = aSdk;
        if (!mwobs::InstallCheapHooks())
        {
            mwobs::Warn("Metal hooks could not be installed; telemetry and profiling are off");
            break;
        }

        mwobs::Log("plugin dir: %s", mwobs::PluginDir().c_str());
        mwobs::ControlStart();
        break;
    }
    case RED4ext::v1::EMainReason::Unload:
    {
        mwobs::ControlStop();
        mwobs::ProfileShutdown();
        mwobs::UninstallCheapHooks();
        mwobs::Log("MacWall Observer unloaded");
        g_logger = nullptr;
        g_handle = nullptr;
        g_sdk = nullptr;
        break;
    }
    }

    return true;
}

RED4EXT_C_EXPORT void RED4EXT_CALL Query(RED4ext::v1::PluginInfo* aInfo)
{
    aInfo->sdk = RED4EXT_V1_SDK_VERSION_CURRENT;
    aInfo->name = L"MacWall Observer";
    aInfo->author = L"cp2077-epic-modkit";
    aInfo->version = RED4EXT_V1_SEMVER(0, 5, 0);
    aInfo->runtime = RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT;
}

RED4EXT_C_EXPORT uint32_t RED4EXT_CALL Supports()
{
    return RED4EXT_API_VERSION_1;
}
