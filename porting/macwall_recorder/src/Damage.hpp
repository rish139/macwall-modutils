#pragma once
#include <RED4ext/Api/v1/PluginHandle.hpp>
#include <RED4ext/Api/v1/Sdk.hpp>
#include <cstdint>

namespace rec
{
void HookGame(RED4ext::v1::PluginHandle aHandle, const RED4ext::v1::Sdk* aSdk, uintptr_t aGameBase);
}
