// MacWall Recorder: RED4ext entry point. Watches, writes, never changes the game.
#include "Damage.hpp"
#include "Recorder.hpp"

#include <RED4ext/Common.hpp>
#include <RED4ext/Api/ApiVersion.hpp>
#include <RED4ext/Api/v1/EMainReason.hpp>
#include <RED4ext/Api/v1/GameState.hpp>
#include <RED4ext/Api/v1/PluginInfo.hpp>
#include <RED4ext/Api/v1/Runtime.hpp>
#include <RED4ext/Api/v1/SemVer.hpp>
#include <RED4ext/Api/v1/Version.hpp>
#include <RED4ext/GameStates.hpp>

#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <unistd.h>

#include <cstring>

namespace
{
constexpr uint8_t kUuid[16] = {0xC2, 0xBD, 0xBD, 0x51, 0x5F, 0x20, 0x3C, 0x93,
                               0xBB, 0xC2, 0x8A, 0x0A, 0x3C, 0x7D, 0x36, 0xD6};

// The game image, or null when it is not the build the addresses belong to.
const mach_header_64* Game()
{
    for (uint32_t i = 0; i < _dyld_image_count(); ++i)
    {
        const auto* header = reinterpret_cast<const mach_header_64*>(_dyld_get_image_header(i));
        if (!header || header->magic != MH_MAGIC_64 || header->filetype != MH_EXECUTE)
            continue;
        const auto* cursor = reinterpret_cast<const uint8_t*>(header + 1);
        for (uint32_t c = 0; c < header->ncmds; ++c)
        {
            const auto* command = reinterpret_cast<const load_command*>(cursor);
            if (command->cmd == LC_UUID)
                return std::memcmp(reinterpret_cast<const uuid_command*>(command)->uuid, kUuid, 16) ? nullptr : header;
            cursor += command->cmdsize;
        }
    }
    return nullptr;
}

std::string Folder()
{
    Dl_info info{};
    dladdr(reinterpret_cast<const void*>(&Folder), &info);
    const std::string path = info.dli_fname ? info.dli_fname : "./x";
    return path.substr(0, path.find_last_of('/'));
}

bool OnRunning(RED4ext::CGameApplication*)
{
    rec::Line("state running");
    rec::SetRunning(true);
    return true;
}
bool OnFrame(RED4ext::CGameApplication*)
{
    rec::Beat();
    return false;
}
bool OnLeaving(RED4ext::CGameApplication*)
{
    rec::SetRunning(false);
    rec::Line("state leaving");
    return true;
}
bool OnShutdown(RED4ext::CGameApplication*)
{
    rec::Line("state shutdown (normal exit)");
    return true;
}
} // namespace

RED4EXT_C_EXPORT bool RED4EXT_CALL Main(RED4ext::v1::PluginHandle aHandle, RED4ext::v1::EMainReason aReason,
                                        const RED4ext::v1::Sdk* aSdk)
{
    if (aReason != RED4ext::v1::EMainReason::Load)
        return true;
    if (!aSdk || !rec::OpenSession(Folder() + "/sessions"))
        return false;
    rec::Line("recorder 0.1.0 pid=%d", getpid());
    const mach_header_64* game = Game();
    if (!game)
    {
        rec::Line("REFUSED: not the game build the addresses were taken from");
        return false;
    }
    rec::WatchImages();
    RED4ext::v1::GameState running{&OnRunning, &OnFrame, &OnLeaving};
    RED4ext::v1::GameState shutdown{&OnShutdown, nullptr, nullptr};
    aSdk->gameStates->Add(aHandle, RED4ext::EGameStateType::Running, &running);
    aSdk->gameStates->Add(aHandle, RED4ext::EGameStateType::Shutdown, &shutdown);
    rec::HookGame(aHandle, aSdk, reinterpret_cast<uintptr_t>(game));
    rec::StartWatch(10000);
    aSdk->logger->Info(aHandle, "MacWall Recorder: watching this session");
    return true;
}

RED4EXT_C_EXPORT void RED4EXT_CALL Query(RED4ext::v1::PluginInfo* aInfo)
{
    aInfo->name = L"MacWall Recorder";
    aInfo->author = L"cp2077-epic-modkit";
    aInfo->version = RED4EXT_V1_SEMVER(0, 1, 0);
    aInfo->runtime = RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT;
    aInfo->sdk = RED4EXT_V1_SDK_VERSION_CURRENT;
}

RED4EXT_C_EXPORT uint32_t RED4EXT_CALL Supports()
{
    return RED4EXT_API_VERSION_1;
}
