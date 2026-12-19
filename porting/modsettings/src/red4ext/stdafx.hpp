#pragma once

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <filesystem>
#include <fstream>
#include <functional>
#include <memory>
#include <thread>
#include <vector>

// The copy is the macOS port: Windows.h / TlHelp32.h do not exist here.
// RED4ext/Common.hpp pulls in the SDK's WinCompat.hpp on non-Windows, which
// supplies HANDLE/HMODULE/MAX_PATH and the atomic/GetModuleHandle shims used by
// RED4ext.cs and the plugin headers.
#if defined(_WIN32) || defined(_WIN64)
#include <Windows.h>
#include <TlHelp32.h>
#else
#include <dlfcn.h>
#include <mach-o/dyld.h>
#include <RED4ext/Common.hpp>
#endif
//#include <detours.h>

#include <RED4ext/RED4ext.hpp>
//#include <spdlog/spdlog.h>
