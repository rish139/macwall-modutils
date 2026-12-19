// MacWall Gateway: a modular guard host for Epic 2.5 macOS.
//
// Guard #1 ("layerproxy-cleanup") is the wardrobe-exit fix.
// Guard #2 ("attach-controller-lock") turns the cross-thread ink byte-lock
// deadlock in 1:0x4c68084 into a skipped attach + log line instead of a frozen
// game (out/infra/macwall-hangguard2.report.md).
// Guard #3 ("layerproxy-dispatch") protects 1:0x4c77f04, which delivers an event
// to the same two LayerProxy weak-handle pairs guard #1 releases; a stale pair
// there crashed the game opening Virtual Atelier (inkLogicController::QueueEvent).
// The plugin checks the game image UUID before attaching anything, so a raw RVA
// can never be applied to an unexpected game build.

#include "ProcessState.hpp"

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
#include <mach/mach.h>
#include <mach/mach_vm.h>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstdarg>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fstream>
#include <string>
#include <thread>

namespace
{
// Guard #1 ("layerproxy-cleanup"): void (void* layerProxy, void* handle).
using LayerProxyCleanup = void (*)(void*, void*);

// Guard #2 ("attach-controller-lock"): 1:0x4c68084 is the game side of
// Raw::inkLayer::RegisterListener, i.e.
//   void (*)(Red::inkLayer* aLayer, const Red::Handle<Red::IScriptable>& aListener)
// Two pointer arguments in x0/x1 and a VOID return (no exit path writes x0),
// so the detour type is the same shape as guard #1: x0 = inkLayer (its byte
// spinlock sits at +0x108), x1 = pointer to a 16-byte Handle {ptr, control}.
// Full disassembly + ABI derivation: out/infra/macwall-hangguard2.report.md.
using InkLayerRegisterListener = void (*)(void*, void*);

struct Guard
{
    const char* name;
    uintptr_t rva;
    LayerProxyCleanup detour;
    LayerProxyCleanup original;
    bool installed;
    bool enabled;
    std::atomic<uint64_t> hits{0};
    std::atomic<uint64_t> skips{0};
    std::atomic<uint64_t> partialReleases{0};
    std::atomic<uint64_t> fullSkips{0};
    std::atomic<int64_t> lastHitMs{0};
    std::atomic<int64_t> lastSkipMs{0};
    std::atomic<uint64_t> timeouts{0};
};

void LayerProxyCleanupDetour(void*, void*);

constexpr uintptr_t kLayerProxyCleanupRva = 0x4c7829c;

// Guard #3 ("layerproxy-dispatch"): void (void* layerProxy, void* event).
// 1:0x4c77f04 locks pair A {+0x38 ptr, +0x40 control}; if its target is alive it
// calls 1:0x4c6da9c(target, event), otherwise it locks pair B {+0x48, +0x50} and
// calls 1:0x4c68064(target, event). It only reads x0+0x38..0x58 and every caller
// (1:0x1e6e6f8, 1:0x4b51860, 1:0x4b59a58, 1:0x4d47f0c) ignores x0 afterwards.
// 2026-12-18 crash: SIGSEGV addr=0x6 at 1:0x4c77f20 (`ldr w9, [x8]`, x8 = the
// +0x40 control = 0x6) under inkLogicController::QueueEvent (1:0x4b5fb78).
void LayerProxyDispatchDetour(void*, void*);

constexpr uintptr_t kLayerProxyDispatchRva = 0x4c77f04;

void InkLayerRegisterListenerDetour(void*, void*);

constexpr uintptr_t kInkLayerRegisterListenerRva = 0x4c68084;
// 1:0x4c680a0 forms x0+0x108 and 1:0x4c680a8 hands it to the wfe byte spinlock
// 1:0x15e0. That helper stores 0x80 ("taken", `mov w8, #-0x80`) and the
// matching release at 1:0x4c6814c is `ldclralb w8, w8, [x19]`, which clears
// bit 7 only when the byte still holds 0x80 (0x80 & ~0x80 == 0).
constexpr uintptr_t kInkLayerLockOffset = 0x108;
constexpr uint8_t kInkLayerLockTaken = 0x80;
constexpr int kInkLayerLockDefaultTimeoutMs = 500;

std::atomic<int> g_attachTimeoutMs{kInkLayerLockDefaultTimeoutMs};
bool g_attachTimeoutInvalid = false;

using ScriptDataDtor = void* (*)(void*);

void* ScriptDataDtorDetour(void*);

constexpr uintptr_t kScriptDataDtorRva = 0x1a51374;

ScriptDataDtor g_dtorOriginal = nullptr;
void (*g_processScriptData)(void*) = nullptr;
std::atomic<bool> g_dtorHookInstalled{false};
std::atomic<bool> g_stop{false};
std::atomic<bool> g_watchdogStarted{false};
bool g_noNapDisabled = false;

// Guard #3 redirect: when the dispatcher is handed an object that is not a proxy but is exactly a layer
// class the proxy normally forwards to, deliver the event to it directly instead of dropping it.
// `dispatch_redirect = off` in macwall.ini restores plain dropping.
std::atomic<bool> g_dispatchRedirect{true};
std::atomic<uint64_t> g_dispatchRedirects{0};

constexpr uint8_t kExpectedUuid[16] = {0xC2, 0xBD, 0xBD, 0x51, 0x5F, 0x20, 0x3C, 0x93,
                                       0xBB, 0xC2, 0x8A, 0x0A, 0x3C, 0x7D, 0x36, 0xD6};
constexpr const char* kExpectedUuidText = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6";

Guard g_guards[] = {
    {"layerproxy-cleanup", kLayerProxyCleanupRva, &LayerProxyCleanupDetour, nullptr, false, true},
    {"attach-controller-lock", kInkLayerRegisterListenerRva, &InkLayerRegisterListenerDetour, nullptr, false,
     true},
    {"layerproxy-dispatch", kLayerProxyDispatchRva, &LayerProxyDispatchDetour, nullptr, false, true},
};

constexpr size_t kLayerProxyGuardIndex = 0;
constexpr size_t kAttachGuardIndex = 1;
constexpr size_t kDispatchGuardIndex = 2;

RED4ext::v1::Logger* g_logger = nullptr;
RED4ext::v1::PluginHandle g_handle = nullptr;
const RED4ext::v1::Sdk* g_sdk = nullptr;

// RED4ext names a plugin's log file from the dylib stem (macwall_gateway-<ts>.log) but
// RotateLogs prunes logs against the lowercased display name ("macwall gateway"), so the
// file is deleted on startup. Mirror every plugin log line to stdout/stderr as well, so
// attach, guard and broker diagnostics stay observable without changing the plugin name.
void LogMessage(RED4ext::v1::Logger* aLogger, RED4ext::v1::PluginHandle aHandle, bool aError,
                const char* aFormat, ...)
{
    char buffer[2048];
    va_list args;
    va_start(args, aFormat);
    std::vsnprintf(buffer, sizeof(buffer), aFormat, args);
    va_end(args);

    if (aLogger)
    {
        if (aError)
            aLogger->Error(aHandle, buffer);
        else
            aLogger->Info(aHandle, buffer);
    }

    FILE* out = aError ? stderr : stdout;
    std::fprintf(out, "[mw] %s\n", buffer);
    std::fflush(out);
}

int64_t NowMs()
{
    timespec now{};
    clock_gettime(CLOCK_MONOTONIC, &now);
    return static_cast<int64_t>(now.tv_sec) * 1000 + now.tv_nsec / 1000000;
}

// Cheap "back off a few cycles" hint between lock attempts (arm64 `yield`,
// the same intent as the game's `wfe` at 1:0x15e8 without its forever loop).
inline void CpuRelax()
{
#if defined(__aarch64__)
    __asm__ __volatile__("yield" ::: "memory");
#else
    std::this_thread::yield();
#endif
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

std::string ConfigPath()
{
    Dl_info info{};
    if (dladdr(reinterpret_cast<void*>(&g_guards), &info) && info.dli_fname)
    {
        std::string path(info.dli_fname);
        const auto slash = path.find_last_of('/');
        if (slash == std::string::npos)
            return "macwall.ini";
        return path.substr(0, slash + 1) + "macwall.ini";
    }

    return "macwall.ini";
}

bool ApplyConfig(const std::string& aPath)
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
            const auto normalized = Lower(value);
            if (normalized == "false" || normalized == "0" || normalized == "no" || normalized == "off")
            {
                for (auto& guard : g_guards)
                    guard.enabled = false;
            }
        }
        else if (key == "disable")
        {
            for (auto& guard : g_guards)
            {
                if (value == guard.name)
                    guard.enabled = false;
            }

            // `disable = no-nap` opts out of the App Nap prevention activity
            // (the watchdog's frontmost logging stays on).
            if (Lower(value) == "no-nap")
                g_noNapDisabled = true;
        }
        else if (key == "dispatch_redirect")
        {
            const auto normalized = Lower(value);
            if (normalized == "false" || normalized == "0" || normalized == "no" || normalized == "off")
                g_dispatchRedirect.store(false, std::memory_order_relaxed);
        }
        else if (key == "attach_timeout_ms")
        {
            // Budget for guard #2's timed acquire of the ink byte lock at
            // x0+0x108. 0 disables the guard (every attach goes straight to the
            // original). Anything unparsable keeps the 500 ms default.
            char* end = nullptr;
            const long parsed = std::strtol(value.c_str(), &end, 10);
            if (end != value.c_str() && *end == '\0' && parsed >= 0 && parsed <= 60000)
                g_attachTimeoutMs.store(static_cast<int>(parsed), std::memory_order_relaxed);
            else
                g_attachTimeoutInvalid = true;
        }
    }

    return true;
}

// True when [aAddress, aAddress+n) is readable in this process. mach_vm_
// read_overwrite fails cleanly instead of faulting, so a bad pointer becomes a
// skip (a leak) rather than a signal.
bool ProbeReadable(uintptr_t aAddress, size_t aSize)
{
    // mach_vm_read_overwrite writes aSize bytes into scratch: the buffer must cover every caller
    // (1.3.1 overflowed the old 16-byte buffer with a 0x60-byte probe and aborted in __stack_chk_fail).
    uint8_t scratch[256] = {};
    if (aSize == 0 || aSize > sizeof(scratch))
        return false;
    mach_vm_size_t read = 0;
    const kern_return_t kr =
        mach_vm_read_overwrite(mach_task_self(), static_cast<mach_vm_address_t>(aAddress),
                               static_cast<mach_vm_size_t>(aSize),
                               reinterpret_cast<mach_vm_address_t>(scratch), &read);
    return kr == KERN_SUCCESS && read == aSize;
}

bool ReadQword(uintptr_t aAddress, uint64_t& aOut)
{
    if (aAddress < 0x10000 || (aAddress & 0x7) != 0 || !ProbeReadable(aAddress, 8))
        return false;
    aOut = *reinterpret_cast<const uint64_t*>(aAddress);
    return true;
}

// Image-relative form of a pointer into the game image (so a vtable can be looked up with nm in
// the unslid binary); the raw value for anything else.
uint64_t ImageRel(uint64_t aValue)
{
    static const uintptr_t base = reinterpret_cast<uintptr_t>(GameImageHeader());
    return (base && aValue >= base && aValue - base < 0x20000000ull) ? aValue - base : aValue;
}

// Class identity of an object for the guard diagnostics: its first qword (vtable) and, for an
// IScriptable-derived object (RED4ext SDK: nativeType at +0x30, CClass::name at +0x18), the class name
// hash (FNV-1a 64, same as CName). Reads are probed, so a garbage pointer never faults.
struct ObjectInfo
{
    uint64_t vtable = 0;
    uint64_t classHash = 0;
    bool vtableOk = false;
    bool classOk = false;
};

ObjectInfo DescribeObject(uintptr_t aObject)
{
    ObjectInfo info;
    uint64_t vtable = 0;
    if (!ReadQword(aObject, vtable))
        return info;
    info.vtable = ImageRel(vtable);
    info.vtableOk = true;
    uint64_t type = 0;
    uint64_t hash = 0;
    if (ReadQword(aObject + 0x30, type) && ReadQword(static_cast<uintptr_t>(type) + 0x18, hash))
    {
        info.classHash = hash;
        info.classOk = true;
    }
    return info;
}

// Tiny "first time seen" set for logging which classes a guard normally sees (races only cost a duplicate line).
struct SeenSet
{
    std::atomic<uint64_t> keys[48];
    std::atomic<uint32_t> count{0};

    bool Contains(uint64_t aKey) const
    {
        const auto n = std::min<uint32_t>(count.load(std::memory_order_relaxed), 48);
        for (uint32_t i = 0; i < n; ++i)
        {
            if (keys[i].load(std::memory_order_relaxed) == aKey)
                return true;
        }
        return false;
    }

    bool MarkNew(uint64_t aKey)
    {
        const auto n = std::min<uint32_t>(count.load(std::memory_order_relaxed), 48);
        for (uint32_t i = 0; i < n; ++i)
        {
            if (keys[i].load(std::memory_order_relaxed) == aKey)
                return false;
        }
        const auto idx = count.fetch_add(1, std::memory_order_relaxed);
        if (idx >= 48)
            return false;
        keys[idx].store(aKey, std::memory_order_relaxed);
        return true;
    }
};

SeenSet g_dispatchVtables;
SeenSet g_dispatchEventClasses;
// Raw (runtime) vtables of the layer objects the proxy's pair A / pair B handles point at on normal
// dispatches. Pair A targets are delivered to by 1:0x4c6da9c (listener list at +0xd0), pair B targets
// by 1:0x4c68064 (listener list at +0xa8); both pass (layer, THandle<Event>*).
SeenSet g_pairAVtables;
SeenSet g_pairBVtables;
constexpr uintptr_t kPairAConnectorRva = 0x4c6da9c;
constexpr uintptr_t kPairBConnectorRva = 0x4c68064;
using LayerConnector = void (*)(void*, void*);

uintptr_t ImageBase()
{
    static const uintptr_t base = reinterpret_cast<uintptr_t>(GameImageHeader());
    return base;
}

// A handle pair (target pointer + weak-handle control block) is sound exactly
// when the original helper could safely process it (report §6.1). Empty
// controls are sound: the original skips them itself.
bool PairSound(uintptr_t aPtr, uintptr_t aControl)
{
    if (aControl == 0)
        return true;
    if (aControl < 0x10000 || (aControl & 0x7) != 0)
        return false;
    if (!ProbeReadable(aControl, 8)) // u32 strong + u32 weak
        return false;
    if (aPtr == 0)
        return true; // original locks/releases the strong ref only, no callback
    if (aPtr < 0x10000 || (aPtr & 0x7) != 0)
        return false;
    return ProbeReadable(aPtr, 8); // target object header
}

void LayerProxyCleanupDetour(void* aLayerProxy, void* aHandle)
{
    auto& guard = g_guards[kLayerProxyGuardIndex];

    if (!aLayerProxy)
        return;

    // The helper at 1:0x4c7829c releases two INDEPENDENT weak-handle pairs:
    // pair A {+0x38 ptr, +0x40 control} and pair B {+0x48 ptr, +0x50 control}
    // (out/infra/layerproxy-freeze.report.md §1). Values seen in crashes are
    // not pointers at all: 0x13 at +0x40 (wardrobe), 0x2 at +0x50 and
    // 0x100000013 at +0x40 (2026-12-17, in game with They Will Remember /
    // Dark Future HUD). A real control block is an allocated object: 8-byte
    // aligned and readable. Validate each pair separately so one stale pair
    // never skips the other pair's valid deregistration.
    const auto base = reinterpret_cast<uintptr_t>(aLayerProxy);
    const uintptr_t ptrA = *reinterpret_cast<const uintptr_t*>(base + 0x38);
    const uintptr_t ctrlA = *reinterpret_cast<const uintptr_t*>(base + 0x40);
    const uintptr_t ptrB = *reinterpret_cast<const uintptr_t*>(base + 0x48);
    const uintptr_t ctrlB = *reinterpret_cast<const uintptr_t*>(base + 0x50);
    const bool okA = PairSound(ptrA, ctrlA);
    const bool okB = PairSound(ptrB, ctrlB);
    const auto now = NowMs();

    if (okA && okB)
    {
        guard.hits.fetch_add(1, std::memory_order_relaxed);
        guard.lastHitMs.store(now, std::memory_order_relaxed);
        if (guard.original)
            guard.original(aLayerProxy, aHandle);
        return;
    }

    const auto skipNo = guard.skips.fetch_add(1, std::memory_order_relaxed) + 1;
    guard.lastSkipMs.store(now, std::memory_order_relaxed);
    const bool partial = okA || okB;
    if (partial)
        guard.partialReleases.fetch_add(1, std::memory_order_relaxed);
    else
        guard.fullSkips.fetch_add(1, std::memory_order_relaxed);

    // Rate limit: first 8 skips, then every 64th.
    if (skipNo <= 8 || (skipNo % 64) == 0)
    {
        const uintptr_t control = !okA ? ctrlA : ctrlB;
        const unsigned offset = !okA ? 0x40 : 0x50;
        const auto hitCount = guard.hits.load(std::memory_order_relaxed);
        const char* released = partial ? "partial" : "none";
        void* caller = __builtin_return_address(0);

        if (g_logger)
        {
            LogMessage(g_logger, g_handle, false,
                            "macwall: guard %s skipping stale LayerProxy control=%p (at +0x%x) ptr=%p "
                            "arg2=%p skip#%llu hit#%llu pA=%p cA=%p pB=%p cB=%p okA=%d okB=%d released=%s "
                            "caller=%p",
                            guard.name, reinterpret_cast<void*>(control), offset, aLayerProxy, aHandle,
                            static_cast<unsigned long long>(skipNo), static_cast<unsigned long long>(hitCount),
                            reinterpret_cast<void*>(ptrA), reinterpret_cast<void*>(ctrlA),
                            reinterpret_cast<void*>(ptrB), reinterpret_cast<void*>(ctrlB), okA ? 1 : 0,
                            okB ? 1 : 0, released, caller);
        }

        std::fprintf(stdout,
                     "[mw] guard %s skipped stale LayerProxy control=%p at +0x%x skip#%llu hit#%llu "
                     "x0=%p pA=%p cA=%p pB=%p cB=%p okA=%d okB=%d released=%s caller=%p\n",
                     guard.name, reinterpret_cast<void*>(control), offset,
                     static_cast<unsigned long long>(skipNo), static_cast<unsigned long long>(hitCount),
                     aLayerProxy, reinterpret_cast<void*>(ptrA), reinterpret_cast<void*>(ctrlA),
                     reinterpret_cast<void*>(ptrB), reinterpret_cast<void*>(ctrlB), okA ? 1 : 0, okB ? 1 : 0,
                     released, caller);
        std::fflush(stdout);
    }

    if (!partial)
        return; // both pairs unsound: nothing safe to release

    // Run the original helper on a stack copy of the object with every unsound
    // pair zeroed. The helper reads only x0+0x38..0x50 and never writes x0/x1
    // (§6.2), so the sound pair keeps its exact {ptr, control} bytes while the
    // zero control makes the original take its own skip path for the other.
    alignas(16) uint8_t shim[0x58] = {};
    if (okA)
        std::memcpy(shim + 0x38, reinterpret_cast<const void*>(base + 0x38), 16);
    if (okB)
        std::memcpy(shim + 0x48, reinterpret_cast<const void*>(base + 0x48), 16);
    if (guard.original)
        guard.original(shim, aHandle);
}

// Guard #3. Same pair validation as guard #1. Both pairs sound: call the
// original untouched (the hot path). One pair stale: run the original on a
// stack copy with the stale pair zeroed, so it treats that target as gone and
// delivers to the sound one, exactly as it would for an expired handle. Both
// stale: drop the event (a lost UI event instead of a crash).
void LayerProxyDispatchDetour(void* aLayerProxy, void* aEvent)
{
    auto& guard = g_guards[kDispatchGuardIndex];

    if (!aLayerProxy)
        return;

    const auto base = reinterpret_cast<uintptr_t>(aLayerProxy);
    const uintptr_t ptrA = *reinterpret_cast<const uintptr_t*>(base + 0x38);
    const uintptr_t ctrlA = *reinterpret_cast<const uintptr_t*>(base + 0x40);
    const uintptr_t ptrB = *reinterpret_cast<const uintptr_t*>(base + 0x48);
    const uintptr_t ctrlB = *reinterpret_cast<const uintptr_t*>(base + 0x50);
    const bool okA = PairSound(ptrA, ctrlA);
    const bool okB = PairSound(ptrB, ctrlB);
    const auto now = NowMs();

    if (okA && okB)
    {
        const auto hitNo = guard.hits.fetch_add(1, std::memory_order_relaxed) + 1;
        guard.lastHitMs.store(now, std::memory_order_relaxed);
        // Sampled class census of the NORMAL traffic (first 400 hits, then every 128th): records the classes the
        // redirect below relies on. Silent since 1.5.1 (it printed "[mw] dispatch census" lines for the VA investigation).
        if (hitNo <= 400 || (hitNo % 128) == 0)
        {
            const ObjectInfo target = DescribeObject(base);
            uint64_t eventObject = 0;
            ReadQword(reinterpret_cast<uintptr_t>(aEvent), eventObject);
            const ObjectInfo event = DescribeObject(static_cast<uintptr_t>(eventObject));
            if (target.vtableOk && g_dispatchVtables.MarkNew(target.vtable))
            {
                // census entry recorded silently (printing removed in 1.5.1)
            }
            uint64_t vtA = 0;
            uint64_t vtB = 0;
            if (ptrA != 0 && ReadQword(ptrA, vtA) && g_pairAVtables.MarkNew(vtA))
            {
                // census entry recorded silently (printing removed in 1.5.1)
            }
            if (ptrB != 0 && ReadQword(ptrB, vtB) && g_pairBVtables.MarkNew(vtB))
            {
                // census entry recorded silently (printing removed in 1.5.1)
            }
            if (event.classOk && g_dispatchEventClasses.MarkNew(event.classHash))
            {
                // census entry recorded silently (printing removed in 1.5.1)
            }
        }
        if (guard.original)
            guard.original(aLayerProxy, aEvent);
        return;
    }

    // Not a proxy at all? If the object is exactly one of the layer classes the proxy forwards to,
    // deliver the event to it the way the proxy would have (same connector, same arguments).
    if (!okA && !okB && g_dispatchRedirect.load(std::memory_order_relaxed) && ImageBase() != 0)
    {
        uint64_t targetVtable = 0;
        if (ReadQword(base, targetVtable))
        {
            const bool isA = g_pairAVtables.Contains(targetVtable);
            const bool isB = g_pairBVtables.Contains(targetVtable);
            if (isA != isB)
            {
                const auto n = g_dispatchRedirects.fetch_add(1, std::memory_order_relaxed) + 1;
                if (n <= 8 || (n % 64) == 0)
                {
                    uint64_t eventObject = 0;
                    ReadQword(reinterpret_cast<uintptr_t>(aEvent), eventObject);
                    const ObjectInfo event = DescribeObject(static_cast<uintptr_t>(eventObject));
                    std::fprintf(stdout,
                                 "[mw] guard %s redirect#%llu: x0=%p vtable=0x%llx is a pair-%c layer class, "
                                 "delivering event class=%llu to it directly\n",
                                 guard.name, static_cast<unsigned long long>(n), aLayerProxy,
                                 static_cast<unsigned long long>(ImageRel(targetVtable)), isA ? 'A' : 'B',
                                 static_cast<unsigned long long>(event.classHash));
                    std::fflush(stdout);
                }
                const auto connector = reinterpret_cast<LayerConnector>(
                    ImageBase() + (isA ? kPairAConnectorRva : kPairBConnectorRva));
                connector(aLayerProxy, aEvent);
                return;
            }
        }
    }

    const auto skipNo = guard.skips.fetch_add(1, std::memory_order_relaxed) + 1;
    guard.lastSkipMs.store(now, std::memory_order_relaxed);
    const bool partial = okA || okB;
    if (partial)
        guard.partialReleases.fetch_add(1, std::memory_order_relaxed);
    else
        guard.fullSkips.fetch_add(1, std::memory_order_relaxed);

    if (skipNo <= 8 || (skipNo % 64) == 0)
    {
        const uintptr_t control = !okA ? ctrlA : ctrlB;
        const unsigned offset = !okA ? 0x40 : 0x50;
        const char* delivered = partial ? (okA ? "A" : "B") : "dropped";
        void* caller = __builtin_return_address(0);

        // What the stale target and the dropped event actually are, plus the target's first 0x60 bytes.
        const ObjectInfo target = DescribeObject(base);
        uint64_t eventObject = 0;
        const bool eventHandleOk = ReadQword(reinterpret_cast<uintptr_t>(aEvent), eventObject);
        const ObjectInfo event = DescribeObject(static_cast<uintptr_t>(eventObject));
        std::fprintf(stdout,
                     "[mw] guard %s diag skip#%llu: target vtable=%s0x%llx event_obj=%p(%s) event vtable=0x%llx "
                     "event class=%llu%s\n",
                     guard.name, static_cast<unsigned long long>(skipNo), target.vtableOk ? "" : "UNREADABLE ",
                     static_cast<unsigned long long>(target.vtable), reinterpret_cast<void*>(eventObject),
                     eventHandleOk ? "ok" : "unreadable", static_cast<unsigned long long>(event.vtable),
                     static_cast<unsigned long long>(event.classHash), event.classOk ? "" : " (not IScriptable?)");
        if (skipNo <= 2 && ProbeReadable(base, 0x60))
        {
            const auto* q = reinterpret_cast<const uint64_t*>(base);
            std::fprintf(stdout,
                         "[mw] guard %s diag target dump x0=%p: %016llx %016llx %016llx %016llx %016llx %016llx "
                         "%016llx %016llx %016llx %016llx %016llx %016llx\n",
                         guard.name, aLayerProxy, static_cast<unsigned long long>(q[0]),
                         static_cast<unsigned long long>(q[1]), static_cast<unsigned long long>(q[2]),
                         static_cast<unsigned long long>(q[3]), static_cast<unsigned long long>(q[4]),
                         static_cast<unsigned long long>(q[5]), static_cast<unsigned long long>(q[6]),
                         static_cast<unsigned long long>(q[7]), static_cast<unsigned long long>(q[8]),
                         static_cast<unsigned long long>(q[9]), static_cast<unsigned long long>(q[10]),
                         static_cast<unsigned long long>(q[11]));
        }
        std::fflush(stdout);

        if (g_logger)
        {
            LogMessage(g_logger, g_handle, false,
                            "macwall: guard %s stale LayerProxy control=%p (at +0x%x) ptr=%p event=%p skip#%llu "
                            "pA=%p cA=%p pB=%p cB=%p event_to=%s caller=%p",
                            guard.name, reinterpret_cast<void*>(control), offset, aLayerProxy, aEvent,
                            static_cast<unsigned long long>(skipNo), reinterpret_cast<void*>(ptrA),
                            reinterpret_cast<void*>(ctrlA), reinterpret_cast<void*>(ptrB),
                            reinterpret_cast<void*>(ctrlB), delivered, caller);
        }

        std::fprintf(stdout,
                     "[mw] guard %s stale LayerProxy control=%p at +0x%x skip#%llu x0=%p pA=%p cA=%p pB=%p cB=%p "
                     "event_to=%s caller=%p\n",
                     guard.name, reinterpret_cast<void*>(control), offset, static_cast<unsigned long long>(skipNo),
                     aLayerProxy, reinterpret_cast<void*>(ptrA), reinterpret_cast<void*>(ctrlA),
                     reinterpret_cast<void*>(ptrB), reinterpret_cast<void*>(ctrlB), delivered, caller);
        std::fflush(stdout);
    }

    if (!partial)
        return;

    alignas(16) uint8_t shim[0x58] = {};
    if (okA)
        std::memcpy(shim + 0x38, reinterpret_cast<const void*>(base + 0x38), 16);
    if (okB)
        std::memcpy(shim + 0x48, reinterpret_cast<const void*>(base + 0x48), 16);
    if (guard.original)
        guard.original(shim, aEvent);
}

// Guard #2. 1:0x4c68084 (Raw::inkLayer::RegisterListener) takes the byte
// spinlock at x0+0x108 (1:0x15e0) as its very first action, before any work.
// In the 2026-12-18 freeze the main thread was parked in job::JobHandle::Wait()
// on the job worker running this call, while that worker spun in 1:0x15ec
// forever on the lock (out/infra/freeze-stack-id.report.md §6). So: acquire the
// lock with a deadline; on success release it and let the original re-acquire
// (its acquire is then uncontended, exactly as the game expects); on timeout
// skip the attach entirely (void return: no exit path of the original writes
// x0, and both in-image callers ignore x0 after the call).
void InkLayerRegisterListenerDetour(void* aLayer, void* aListenerHandle)
{
    auto& guard = g_guards[kAttachGuardIndex];

    const int timeoutMs = g_attachTimeoutMs.load(std::memory_order_relaxed);
    if (timeoutMs <= 0)
    {
        // Guard disabled by config: pure pass-through, no probes, no counters.
        if (guard.original)
            guard.original(aLayer, aListenerHandle);
        return;
    }

    const auto base = reinterpret_cast<uintptr_t>(aLayer);
    const uintptr_t lockAddr = base + kInkLayerLockOffset;

    // Never dereference an unprobed pointer: a null/garbage x0 is a skip, not a
    // fault. The lock is a single byte at x0+0x108 (1:0x4c68148/0x4c6814c).
    if (!aLayer || !ProbeReadable(lockAddr, 1))
    {
        const auto no = guard.timeouts.fetch_add(1, std::memory_order_relaxed) + 1;
        guard.lastSkipMs.store(NowMs(), std::memory_order_relaxed);
        if (no <= 8 || (no % 64) == 0)
        {
            const auto hitCount = guard.hits.load(std::memory_order_relaxed);
            void* caller = __builtin_return_address(0);
            if (g_logger)
            {
                LogMessage(g_logger, g_handle, false,
                                "macwall: guard %s unreadable x0=%p (lock at +0x%x) timeout#%llu hit#%llu "
                                "caller=%p",
                                guard.name, aLayer, kInkLayerLockOffset,
                                static_cast<unsigned long long>(no),
                                static_cast<unsigned long long>(hitCount), caller);
            }
            std::fprintf(stdout,
                         "[mw] guard %s unreadable x0=%p lock=+0x%x timeout#%llu hit#%llu caller=%p\n",
                         guard.name, aLayer, static_cast<unsigned>(kInkLayerLockOffset),
                         static_cast<unsigned long long>(no),
                         static_cast<unsigned long long>(hitCount), caller);
            std::fflush(stdout);
        }
        return;
    }

    auto* lock = reinterpret_cast<uint8_t*>(lockAddr);

    // Stale-byte fast path: the game's lock byte only ever holds 0 (free) or
    // 0x80 (taken). The release (`ldclralb`, clears bit 7 only when the byte is
    // exactly 0x80) can never turn any other value into 0, and the acquire
    // CAS(0 -> 0x80) can never succeed on it — so a byte that is neither 0 nor
    // 0x80 is a dead lock and waiting is provably pointless. Observed in the
    // wild: 0xb0 on the TWR popup attach (2026-12-18 session). Skip at once;
    // the bounded wait below stays reserved for genuine 0x80 contention.
    const auto preByte = __atomic_load_n(lock, __ATOMIC_RELAXED);
    if (preByte != 0 && preByte != kInkLayerLockTaken)
    {
        const auto no = guard.timeouts.fetch_add(1, std::memory_order_relaxed) + 1;
        guard.lastSkipMs.store(NowMs(), std::memory_order_relaxed);
        if (no <= 8 || (no % 64) == 0)
        {
            const auto hitCount = guard.hits.load(std::memory_order_relaxed);
            void* caller = __builtin_return_address(0);
            if (g_logger)
            {
                LogMessage(g_logger, g_handle, false,
                                "macwall: guard %s stale lock byte 0x%02x (dead, skipped instantly) x0=%p "
                                "lock=+0x%x skip#%llu hit#%llu caller=%p",
                                guard.name, static_cast<unsigned>(preByte), aLayer,
                                static_cast<unsigned>(kInkLayerLockOffset),
                                static_cast<unsigned long long>(no),
                                static_cast<unsigned long long>(hitCount), caller);
            }
            std::fprintf(stdout,
                         "[mw] guard %s stale lock byte 0x%02x (dead, skipped instantly) x0=%p lock=+0x%x "
                         "skip#%llu hit#%llu caller=%p\n",
                         guard.name, static_cast<unsigned>(preByte), aLayer,
                         static_cast<unsigned>(kInkLayerLockOffset),
                         static_cast<unsigned long long>(no),
                         static_cast<unsigned long long>(hitCount), caller);
            std::fflush(stdout);
        }
        return;
    }
    const auto startMs = NowMs();
    const auto deadline = startMs + timeoutMs;
    bool acquired = false;

    while (!acquired)
    {
        // A short burst of CAS 0 -> 0x80 (acquire) attempts reproduces the
        // game's 1:0x15e0 sequence (ldaxrb / casalb) without its unbounded wfe.
#if defined(__clang__)
#pragma clang loop unroll(disable)
#endif
        for (int i = 0; i < 64; ++i)
        {
            uint8_t expected = 0;
            if (__atomic_compare_exchange_n(lock, &expected, kInkLayerLockTaken, false, __ATOMIC_ACQUIRE,
                                            __ATOMIC_RELAXED))
            {
                acquired = true;
                break;
            }
            CpuRelax();
        }
        if (acquired || NowMs() >= deadline)
            break;

        // Do not burn a core for the whole window: the holder is another
        // thread, and a 1 ms nap still keeps the release->re-acquire window
        // tiny for the original call below.
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }

    if (!acquired)
    {
        const auto no = guard.timeouts.fetch_add(1, std::memory_order_relaxed) + 1;
        const auto now = NowMs();
        guard.lastSkipMs.store(now, std::memory_order_relaxed);
        const long long elapsedMs = static_cast<long long>(now - startMs);
        if (no <= 8 || (no % 64) == 0)
        {
            const auto hitCount = guard.hits.load(std::memory_order_relaxed);
            const auto held = static_cast<unsigned>(__atomic_load_n(lock, __ATOMIC_RELAXED));
            void* caller = __builtin_return_address(0);
            if (g_logger)
            {
                LogMessage(g_logger, g_handle, false,
                                "macwall: guard %s lock timeout after %lldms (budget %dms) x0=%p lock=%p "
                                "value=0x%02x timeout#%llu hit#%llu caller=%p",
                                guard.name, elapsedMs, timeoutMs, aLayer, reinterpret_cast<void*>(lockAddr), held,
                                static_cast<unsigned long long>(no),
                                static_cast<unsigned long long>(hitCount), caller);
            }
            std::fprintf(stdout,
                         "[mw] guard %s lock timeout after %lldms x0=%p lock=+0x%x value=0x%02x timeout#%llu "
                         "hit#%llu caller=%p\n",
                         guard.name, elapsedMs, aLayer, static_cast<unsigned>(kInkLayerLockOffset), held,
                         static_cast<unsigned long long>(no), static_cast<unsigned long long>(hitCount),
                         caller);
            std::fflush(stdout);
        }

        // Skip the attach. The original returns void and never sets x0 on any
        // path, and neither in-image caller reads x0 back, so a bare return is
        // the ABI-correct "nothing happened".
        return;
    }

    // Release before calling the original: the original immediately takes the
    // same byte again (1:0x4c680a8). This mirrors the game's own unlock
    // `ldclralb w8, w8, [x19]` at 1:0x4c6814c: if the byte is 0x80, clear it.
    uint8_t expected = kInkLayerLockTaken;
    __atomic_compare_exchange_n(lock, &expected, uint8_t{0}, false, __ATOMIC_RELEASE, __ATOMIC_RELAXED);

    guard.hits.fetch_add(1, std::memory_order_relaxed);
    guard.lastHitMs.store(NowMs(), std::memory_order_relaxed);

    if (guard.original)
        guard.original(aLayer, aListenerHandle);
}

void WatchdogThread(int64_t aStartMs)
{
    while (!g_stop.load(std::memory_order_acquire))
    {
        for (int i = 0; i < 50 && !g_stop.load(std::memory_order_acquire); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        if (g_stop.load(std::memory_order_acquire))
            break;

        auto& guard = g_guards[kLayerProxyGuardIndex];
        auto& attachGuard = g_guards[kAttachGuardIndex];
        auto& dispatchGuard = g_guards[kDispatchGuardIndex];
        const auto now = NowMs();
        const auto hitMs = guard.lastHitMs.load(std::memory_order_relaxed);
        const auto skipMs = guard.lastSkipMs.load(std::memory_order_relaxed);
        // -1 means "never happened yet".
        const long long hitAgo = hitMs == 0 ? -1 : static_cast<long long>(now - hitMs);
        const long long skipAgo = skipMs == 0 ? -1 : static_cast<long long>(now - skipMs);
        const int frontmost = macwall_is_frontmost() ? 1 : 0;

        // Guard #2's counters are appended after the unchanged guard #1 fields
        // so existing log readers keep parsing the same prefix.
        std::fprintf(stdout,
                     "[mw] alive t=%llus hits=%llu skips=%llu partial=%llu last_hit_ago_ms=%lld "
                     "last_skip_ago_ms=%lld frontmost=%d attach_hits=%llu attach_timeouts=%llu "
                     "dispatch_hits=%llu dispatch_skips=%llu dispatch_redirects=%llu\n",
                     static_cast<unsigned long long>((now - aStartMs) / 1000),
                     static_cast<unsigned long long>(guard.hits.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(guard.skips.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(guard.partialReleases.load(std::memory_order_relaxed)),
                     hitAgo, skipAgo, frontmost,
                     static_cast<unsigned long long>(attachGuard.hits.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(attachGuard.timeouts.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(dispatchGuard.hits.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(dispatchGuard.skips.load(std::memory_order_relaxed)),
                     static_cast<unsigned long long>(g_dispatchRedirects.load(std::memory_order_relaxed)));
        std::fflush(stdout);
    }
}

void* ScriptDataDtorDetour(void* aEnv)
{
    // The Mod Settings callback must never prevent the game's real destructor
    // from running: process first, swallow its errors, then always forward.
    if (g_processScriptData)
    {
        try
        {
            g_processScriptData(aEnv);
        }
        catch (...)
        {
        }
    }

    // Type pun is deliberate: one pointer argument in x0 on arm64, and the
    // chain head may be Codeware's void(*)(ScriptBundle*) handler.
    if (auto original = g_dtorOriginal)
        return original(aEnv);

    return nullptr;
}

void BrokerScriptDataDtor(uintptr_t aBase, RED4ext::v1::Logger* aLogger, RED4ext::v1::PluginHandle aHandle)
{
    using ChainAttach = bool (*)(uintptr_t, void*, void**);

    struct Peer
    {
        const char* name;
        const char* symbol;
    };

    static constexpr Peer kPeers[] = {
        {"codeware", "codeware_mac_hook_chain_attach"},
        {"archivexl", "archivexl_mac_hook_chain_attach"},
    };

    const auto target = aBase + kScriptDataDtorRva;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(5000);
    bool sawPeerSymbol = false;

    while (!g_stop.load(std::memory_order_acquire) && std::chrono::steady_clock::now() < deadline)
    {
        for (const auto& peer : kPeers)
        {
            auto attach = reinterpret_cast<ChainAttach>(dlsym(RTLD_DEFAULT, peer.symbol));
            if (!attach)
                continue;

            sawPeerSymbol = true;
            void* previous = nullptr;
            if (!attach(target, reinterpret_cast<void*>(&ScriptDataDtorDetour), &previous))
                continue;

            // Exactly once: a second successful chain must not overwrite the
            // original with a pointer back into this plugin (unbounded recursion).
            bool expected = false;
            if (!g_dtorHookInstalled.compare_exchange_strong(expected, true, std::memory_order_acq_rel))
                return;

            g_dtorOriginal = reinterpret_cast<ScriptDataDtor>(previous);

            // Resolve late in case Mod Settings was not loaded when we started.
            if (!g_processScriptData)
                g_processScriptData =
                    reinterpret_cast<void (*)(void*)>(dlsym(RTLD_DEFAULT, "modsettings_process_script_data"));

            if (aLogger)
                LogMessage(aLogger, aHandle, false, "macwall: script-data dtor chained via %s (original=%p, endpoint=%s)",
                               peer.name, previous, g_processScriptData ? "found" : "MISSING");
            return;
        }

        // Codeware's slot lands ~80 ms after this plugin, so the first ticks miss.
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }

    if (g_stop.load(std::memory_order_acquire))
        return;

    // No owning peer. Attaching from this thread would race the loader's plugin
    // map and its thread-suspend path, so fail closed and say exactly why.
    if (aLogger)
    {
        if (sawPeerSymbol)
            LogMessage(aLogger, aHandle, true, "macwall: script-data dtor FAILED (peer present but never chained)");
        else
            LogMessage(aLogger, aHandle, true,
                           "macwall: script-data dtor FAILED (no chain peer; Codeware is required for Mod Settings)");
    }
}
} // namespace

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

        LogMessage(aSdk->logger, aHandle, false, "MacWall Gateway v1.5.1: loading (expected game uuid %s)", kExpectedUuidText);

        const auto* header = GameImageHeader();
        if (!header)
        {
            LogMessage(aSdk->logger, aHandle, true, "macwall: game MH_EXECUTE image header not found");
            return false;
        }

        const auto base = reinterpret_cast<uintptr_t>(header);
        uint8_t uuid[16]{};
        if (!ReadImageUuid(header, uuid))
        {
            LogMessage(aSdk->logger, aHandle, true, "macwall: game image has no readable LC_UUID; refusing to attach any guard");
            return true;
        }

        const auto actualUuid = FormatUuid(uuid);
        if (std::memcmp(uuid, kExpectedUuid, sizeof(uuid)) != 0)
        {
            LogMessage(aSdk->logger, aHandle, true,
                                 "macwall: game uuid=%s does not match expected uuid=%s; refusing to attach any guard",
                                 actualUuid.c_str(), kExpectedUuidText);
            return true;
        }

        LogMessage(aSdk->logger, aHandle, false, "macwall: game uuid=%s (base=%p)", actualUuid.c_str(),
                            reinterpret_cast<void*>(base));

        g_sdk = aSdk;
        g_stop.store(false, std::memory_order_release);

        // App Nap prevention + liveness watchdog start as early as the UUID
        // gate allows, so a future boot log can distinguish a real freeze from
        // a backgrounded/throttled game. Config is read first so
        // `disable = no-nap` is honoured.
        const auto configPath = ConfigPath();
        const bool configFound = ApplyConfig(configPath);
        LogMessage(aSdk->logger, aHandle, false, "macwall: config %s: %s", configPath.c_str(),
                            configFound ? "loaded" : "not present, all guards enabled by default");

        const int attachTimeoutMs = g_attachTimeoutMs.load(std::memory_order_relaxed);
        LogMessage(aSdk->logger, aHandle, false,
                            "macwall: guard %s timeout=%dms%s (macwall.ini key attach_timeout_ms)",
                            g_guards[kAttachGuardIndex].name, attachTimeoutMs,
                            g_attachTimeoutInvalid ? " [invalid attach_timeout_ms ignored, default kept]" : "");

        if (g_noNapDisabled)
        {
            LogMessage(aSdk->logger, aHandle, false, "macwall: no-nap disabled by config (disable = no-nap)");
        }
        else if (macwall_begin_no_nap())
        {
            LogMessage(
                aSdk->logger, aHandle, false, "macwall: no-nap active (NSActivityUserInitiatedAllowingIdleSystemSleep)");
        }
        else
        {
            LogMessage(aSdk->logger, aHandle, true, "macwall: no-nap FAILED to start");
        }

        if (!g_watchdogStarted.exchange(true, std::memory_order_acq_rel))
        {
            const auto startMs = NowMs();
            std::thread(&WatchdogThread, startMs).detach();
            LogMessage(aSdk->logger, aHandle, false, "macwall: watchdog started (5 s cadence, stdout [mw] alive lines)");
        }

        g_processScriptData =
            reinterpret_cast<void (*)(void*)>(dlsym(RTLD_DEFAULT, "modsettings_process_script_data"));
        if (g_processScriptData)
            LogMessage(aSdk->logger, aHandle, false, "macwall: modsettings_process_script_data found");
        else
            LogMessage(aSdk->logger, aHandle, false,
                                "macwall: modsettings_process_script_data not found (destructor will still run)");

        std::thread([base, logger = aSdk->logger, handle = aHandle]() {
            BrokerScriptDataDtor(base, logger, handle);
        }).detach();

        for (auto& guard : g_guards)
        {
            // `attach_timeout_ms = 0` is the "always call the original" switch:
            // the guard is not even hooked, so guard #2 costs nothing.
            if (guard.detour == &InkLayerRegisterListenerDetour && attachTimeoutMs <= 0)
            {
                guard.enabled = false;
                LogMessage(aSdk->logger, aHandle, false,
                                    "macwall: guard %s disabled by attach_timeout_ms=0 (always calls original)",
                                    guard.name);
            }

            const auto target = reinterpret_cast<void*>(base + guard.rva);
            LogMessage(aSdk->logger, aHandle, false, "macwall: guard %s rva=0x%lx target=%p enabled=%s", guard.name,
                                static_cast<unsigned long>(guard.rva), target, guard.enabled ? "true" : "false");

            if (!guard.enabled)
                continue;

            if (!aSdk->hooking->Attach(aHandle, target, reinterpret_cast<void*>(guard.detour),
                                       reinterpret_cast<void**>(&guard.original)))
            {
                LogMessage(aSdk->logger, aHandle, true, "macwall: guard %s hook attach failed", guard.name);
                continue;
            }

            guard.installed = true;
            LogMessage(aSdk->logger, aHandle, false, "macwall: guard %s attached, original=%p", guard.name,
                                reinterpret_cast<void*>(guard.original));
        }

        break;
    }
    case RED4ext::v1::EMainReason::Unload:
    {
        const auto* header = GameImageHeader();
        const auto base = reinterpret_cast<uintptr_t>(header);
        if (base && aSdk->hooking)
        {
            for (auto& guard : g_guards)
            {
                if (!guard.installed)
                    continue;

                aSdk->hooking->Detach(aHandle, reinterpret_cast<void*>(base + guard.rva));
                guard.installed = false;
                if (aSdk->logger)
                    LogMessage(
                        aSdk->logger, aHandle, false,
                        "macwall: guard %s detached (hits=%llu skips=%llu partial=%llu full=%llu timeouts=%llu)",
                        guard.name,
                        static_cast<unsigned long long>(guard.hits.load(std::memory_order_relaxed)),
                        static_cast<unsigned long long>(guard.skips.load(std::memory_order_relaxed)),
                        static_cast<unsigned long long>(guard.partialReleases.load(std::memory_order_relaxed)),
                        static_cast<unsigned long long>(guard.fullSkips.load(std::memory_order_relaxed)),
                        static_cast<unsigned long long>(guard.timeouts.load(std::memory_order_relaxed)));
            }
        }

        g_stop.store(true, std::memory_order_release);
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
    aInfo->name = L"MacWall Gateway";
    aInfo->author = L"cp2077-epic-modkit";
    aInfo->version = RED4EXT_V1_SEMVER(1, 5, 1);
    aInfo->runtime = RED4EXT_V1_RUNTIME_VERSION_INDEPENDENT;
}

RED4EXT_C_EXPORT uint32_t RED4EXT_CALL Supports()
{
    return RED4EXT_API_VERSION_1;
}
