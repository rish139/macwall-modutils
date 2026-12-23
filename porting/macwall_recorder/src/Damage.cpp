// Looks at every character or object the game has just put together and reports parts whose model path is wrong.
// This is the check that would have named the bald-V bug: a colour name sitting where the hair's mesh path belongs.
#include "Damage.hpp"
#include "Recorder.hpp"

#include <cstring>

namespace rec
{
namespace
{
uintptr_t g_base = 0;

// Game build C2BDBD51 only (Main checks the UUID). First words of each function, checked before anything is hooked.
struct Site
{
    uint32_t rva;
    uint32_t words[5];
};
constexpr Site kReassemble{0x3a9ad30, {0xd10603ff, 0xa9126ffc, 0xa91367fa, 0xa9145ff8, 0xa91557f6}};
constexpr Site kRequest{0x1a1c514, {0xa9bc5ff8, 0xa90157f6, 0xa9024ff4, 0xa9037bfd, 0x9100c3fd}};
constexpr Site kExists{0x3787b54, {0xd10103ff, 0xa9024ff4, 0xa9037bfd, 0x9100c3fd, 0xaa0103f3}};
constexpr uint32_t kNameText = 0x2da66ec;                // CNamePool::Get(const CName&) -> const char*
constexpr uintptr_t kDepot = 0x7d34000 + 0x568958;       // ResourceDepot*, __DATA
constexpr uintptr_t kImageSize = 0x109d2c000 - 0x100000000;
constexpr size_t kEntityTemplate = 0x60, kEntityComponents = 0xA0; // SDK entEntity; the array is ptr, capacity, size
constexpr size_t kComponentName = 0x40;                  // entIComponent::name
constexpr size_t kClassParent = 0x10;                    // CClass::parent

constexpr uint64_t Hash(const char* aText)
{
    uint64_t hash = 0xCBF29CE484222325ull;
    for (; *aText; ++aText)
        hash = (hash ^ static_cast<uint8_t>(*aText)) * 0x100000001B3ull;
    return hash;
}

// Offsets from the RTTI dump of this build (out/epic_rtti_layout.json), derived classes first.
struct Kind
{
    uint64_t name;
    uint16_t path, appearance;
};
constexpr Kind kKinds[] = {{Hash("entMorphTargetSkinnedMeshComponent"), 0x200, 0x238},
                           {Hash("entSkinnedMeshComponent"), 0x228, 0x230},
                           {Hash("entSkinnedClothComponent"), 0x1E0, 0x1F8},
                           {Hash("entMeshComponent"), 0x150, 0x190}};

bool SameWords(const Site& aSite, size_t aFrom)
{
    uint32_t words[5];
    // Another plugin may have hooked the function already, which replaces its first words.
    return Read(g_base + aSite.rva, words) &&
           std::memcmp(words + aFrom, aSite.words + aFrom, (5 - aFrom) * sizeof(uint32_t)) == 0;
}

const char* NameText(uint64_t aHash)
{
    const char* text = reinterpret_cast<const char* (*)(const uint64_t&)>(g_base + kNameText)(aHash);
    return text && *text ? text : "?";
}

bool FileExists(uint64_t aPath)
{
    uintptr_t depot = 0;
    if (!Read(g_base + kDepot, depot) || !depot)
        return true; // cannot tell yet
    return reinterpret_cast<bool (*)(uintptr_t, uint64_t)>(g_base + kExists.rva)(depot, aPath);
}

bool InGame(uintptr_t aAddress) { return aAddress - g_base < kImageSize; }

// Calls a virtual only when the object's table and the entry both lie in the game image.
uintptr_t CallVirtual(uintptr_t aObject, size_t aSlot)
{
    uintptr_t table = 0, function = 0;
    if (!Read(aObject, table) || !InGame(Strip(table)) || !Read(Strip(table) + aSlot, function) ||
        !InGame(Strip(function)))
        return 0;
    return reinterpret_cast<uintptr_t (*)(uintptr_t)>(Strip(function))(aObject);
}

const Kind* KindOf(uintptr_t aComponent)
{
    // Few classes occur, so remember the answer per class object.
    struct Known
    {
        std::atomic<uintptr_t> type;
        std::atomic<const Kind*> kind;
    };
    static Known s_known[256];
    const uintptr_t type = CallVirtual(aComponent, 8); // ISerializable::GetType
    if (!type)
        return nullptr;
    Known& slot = s_known[(type >> 4) % 256];
    if (slot.type.load(std::memory_order_acquire) == type)
        return slot.kind.load(std::memory_order_relaxed);
    const Kind* kind = nullptr;
    uintptr_t walk = type;
    for (int depth = 0; walk && depth < 16 && !kind; ++depth)
    {
        uint64_t name = CallVirtual(walk, 0x10); // rtti::IType::GetName, a CName returned in x0
        for (const Kind& candidate : kKinds)
        {
            if (candidate.name == name)
                kind = &candidate;
        }
        if (!Read(walk + kClassParent, walk))
            break;
    }
    slot.type.store(0, std::memory_order_release);
    slot.kind.store(kind, std::memory_order_relaxed);
    slot.type.store(type, std::memory_order_release);
    return kind;
}

bool FirstTime(uint64_t aKey)
{
    static std::atomic<uint64_t> s_seen[1024];
    for (size_t i = 0; i < 8; ++i)
    {
        auto& slot = s_seen[(aKey + i) % 1024];
        uint64_t empty = 0;
        if (slot.load() == aKey)
            return false;
        if (slot.compare_exchange_strong(empty, aKey))
            return true;
        if (empty == aKey)
            return false;
    }
    return false; // crowded: stay quiet rather than repeat
}

void Inspect(uintptr_t aEntity)
{
    struct
    {
        uintptr_t entries;
        uint32_t capacity, size;
    } components{};
    uint64_t entityPath = 0;
    if (!Read(aEntity + kEntityComponents, components) || components.size > components.capacity ||
        components.size > 4096)
        return;
    Read(aEntity + kEntityTemplate, entityPath);
    static std::atomic<uint32_t> s_lines{0};
    for (uint32_t i = 0; i < components.size; ++i)
    {
        uintptr_t component = 0;
        if (!Read(components.entries + i * 16ull, component) || !component)
            continue;
        const Kind* kind = KindOf(component);
        uint64_t path = 0, appearance = 0, name = 0;
        if (!kind || !Read(component + kind->path, path) || !Read(component + kind->appearance, appearance))
            continue;
        const Verdict verdict = Judge(path, appearance, &FileExists);
        if (verdict == Verdict::Fine)
            continue;
        Read(component + kComponentName, name);
        if (!FirstTime(path * 31 ^ name) || s_lines.fetch_add(1) >= 200)
            continue;
        Line("damage kind=%s component=%s appearance=%s path=0x%016llx entity=0x%016llx",
             verdict == Verdict::NameOverPath ? "name_over_path"
             : verdict == Verdict::PathInName ? "path_in_name"
                                              : "missing_file",
             NameText(name), verdict == Verdict::PathInName ? "?" : NameText(appearance),
             static_cast<unsigned long long>(path), static_cast<unsigned long long>(entityPath));
    }
}

using Reassemble = void (*)(uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t);
Reassemble g_reassemble = nullptr;
std::atomic<uint32_t> g_entities{0};

void OnReassemble(uintptr_t aEntity, uintptr_t a2, uintptr_t a3, uintptr_t a4, uintptr_t a5, uintptr_t a6)
{
    g_reassemble(aEntity, a2, a3, a4, a5, a6);
    if (g_entities.fetch_add(1) == 0)
        Line("damage check running");
    Inspect(aEntity);
}

// Returned through x8, so it must not be trivially copyable.
struct Token
{
    void* instance;
    void* refCount;
    ~Token() {}
};
using RequestResource = Token (*)(void*, const uint64_t*);
RequestResource g_request = nullptr;

Token OnRequest(void* aLoader, const uint64_t* aRequest)
{
    if (aRequest)
        NoteResource(*aRequest);
    return g_request(aLoader, aRequest);
}
} // namespace

void HookGame(RED4ext::v1::PluginHandle aHandle, const RED4ext::v1::Sdk* aSdk, uintptr_t aGameBase)
{
    g_base = aGameBase;
    const auto attach = [&](const char* aName, const Site& aSite, void* aDetour, void** aOriginal) {
        if (Off(aName))
        {
            Line("%s off by switch", aName);
            return;
        }
        // A hook replaces at most the first three words; the rest must be this build's.
        const bool ok = SameWords(aSite, 3) &&
                        aSdk->hooking->Attach(aHandle, reinterpret_cast<void*>(g_base + aSite.rva), aDetour, aOriginal) &&
                        *aOriginal;
        Line("%s %s", aName, ok ? "on" : "NOT ON: the function is not the expected one, or the hook was refused");
    };
    if (SameWords(kExists, 3))
        attach("DAMAGE", kReassemble, reinterpret_cast<void*>(&OnReassemble), reinterpret_cast<void**>(&g_reassemble));
    else
        Line("DAMAGE NOT ON: the file check is not the expected function");
    attach("RESOURCES", kRequest, reinterpret_cast<void*>(&OnRequest), reinterpret_cast<void**>(&g_request));
}
} // namespace rec
