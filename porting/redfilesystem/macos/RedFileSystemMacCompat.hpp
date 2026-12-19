#pragma once

// Force-included before every RedFileSystem TU.
//
// RedFileSystem's Query() sets p_info->runtime = RED4EXT_V1_RUNTIME_VERSION_LATEST. That macro is the
// Windows file version (3.0.88.46235) in both the upstream SDK and the macOS fork, but the macOS
// loader detects the game runtime as 2.5.0.0 and refuses the plugin with
// "is incompatible with the current patch. The requested runtime of the plugin is 3.0.88.46235".
// RedFileSystem does not use runtime-versioned structures that need the exact match, so it declares
// itself runtime-independent, the same way Mod Settings does (porting/modsettings/src/red4ext/Main.cpp).
#include <RED4ext/Api/v1/Runtime.hpp>

#undef RED4EXT_V1_RUNTIME_VERSION_LATEST
#define RED4EXT_V1_RUNTIME_VERSION_LATEST RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT
