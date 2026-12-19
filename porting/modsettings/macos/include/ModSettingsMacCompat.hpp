#pragma once

// Bridge between the API names this plugin was written against (the
// jackhumbert/RED4ext.SDK fork's v0 aliases) and the macOS SDK's v1 API.
// Pulling RED4ext.hpp in first also gives IScriptable.hpp a complete CProperty
// when the generated user/SettingsVar.hpp header is included early.

#include <utility>

#include <RED4ext/RED4ext.hpp>

namespace RED4ext
{
using ScriptInstance = void*;

using Sdk = v1::Sdk;
using PluginHandle = v1::PluginHandle;
using PluginInfo = v1::PluginInfo;
using EMainReason = v1::EMainReason;
using Logger = v1::Logger;
using Hooking = v1::Hooking;
using Scripts = v1::Scripts;
using SemVer = v1::SemVer;
using FileVer = v1::FileVer;
using GameState = v1::GameState;
using GameStates = v1::GameStates;
} // namespace RED4ext

// The Windows build uses jackhumbert's UniRelocFunc alias, which is a reloc
// function wrapper with operator(); the macOS SDK only has UniversalRelocFunc,
// which converts to the function pointer. Add the call operator back.
template<typename T>
struct UniRelocFunc : RED4ext::UniversalRelocFunc<T>
{
    using RED4ext::UniversalRelocFunc<T>::UniversalRelocFunc;

    template<typename... Args>
    decltype(auto) operator()(Args&&... aArgs) const
    {
        return (static_cast<T>(*this))(std::forward<Args>(aArgs)...);
    }
};

#ifndef RED4EXT_API_VERSION_LATEST
#define RED4EXT_API_VERSION_LATEST RED4EXT_API_VERSION_1
#endif

#ifndef RED4EXT_SDK_LATEST
#define RED4EXT_SDK_LATEST RED4EXT_V1_SDK_VERSION_CURRENT
#endif

#ifndef RED4EXT_RUNTIME_INDEPENDENT
#define RED4EXT_RUNTIME_INDEPENDENT RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT
#endif

#ifndef RED4EXT_SEMVER
#define RED4EXT_SEMVER(major, minor, patch) RED4EXT_V1_SEMVER(major, minor, patch)
#endif
