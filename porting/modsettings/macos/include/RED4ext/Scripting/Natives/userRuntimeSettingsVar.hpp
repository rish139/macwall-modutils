#pragma once

// Epic 2.5 arm64 layout of the game's internal settings-var implementation
// (`userSettings::Var`), reconstructed from the game binary, not from the
// Windows SDK.
//
// The script-visible `user::SettingsVar` (generated header) is a 0x48-byte
// wrapper: its method handlers load the impl pointer from [wrapper + 0x40] and
// then read the fields below. This struct models that impl. Do not derive it
// from user::SettingsVar.
//
// Evidence (all exact LC_FUNCTION_STARTS, disassembled):
//   GetName             1:0x4c2c6fc  ldr [impl+0x08]
//   GetGroupPath        1:0x4c2c71c  ldr [impl+0x10]
//   GetDisplayName      1:0x4c2c854  ldr [impl+0x18]
//   GetDisplayNameKeys  1:0x4c2c874  size at impl+0x2c, data at impl+0x20
//   GetDescription      1:0x4c2c944  ldr [impl+0x30]
//   GetWarning          1:0x4c2c964  ldr [impl+0x38]
//   GetType             1:0x4c2c984  ldrb [impl+0x40]
//   GetUpdatePolicy     1:0x4c2c9a4  ldrb [impl+0x41]
//   flags (u32)         1:0x4c2ca0c  ubfx [impl+0x44] (visible=2, disabled=11, ...)
//   GetOrder            1:0x4c2cb10  ldr [impl+0x48]
//   vtable              2:0x19fb68 (abs 0x1078fbb68)
//     +0x00 GetType, +0x08/+0x10 dtors, +0x18 WasModifiedSinceLastSave,
//     +0x20 HasRequestedValue, +0x28 IsDefault, +0x30 RestoreDefault,
//     +0x38 SetRequestedValue, +0x40 AcceptChange, +0x48 RejectChange,
//     +0x50 MarkAsSaved, +0x58 LoadValue.
//
// Derived value storage (game's Var* classes): Bool 0x54/0x55/0x56/0x57;
// 4-byte 0x54/0x58/0x5c/0x60 (+min 0x64/max 0x68/step 0x6c); 8-byte CName
// 0x58/0x60/0x68/0x70. The plugin's RuntimeVariable<T> keeps that order.

#include <cstdint>

#include <RED4ext/RED4ext.hpp>
#include <RED4ext/CName.hpp>
#include <RED4ext/Common.hpp>
#include <RED4ext/Containers/DynArray.hpp>

namespace RED4ext
{
namespace user
{
// MUST match the game's script enum `ConfigVarType` (InGameConfigVarType):
//   Bool=0, Int=1, Float=2, Name=3, IntList=4, FloatList=5, StringList=6, NameList=7, Button=8.
// The script-visible ConfigVar.GetType() reads this byte verbatim (GetType 1:0x4c2c984
// does `ldrb [impl+0x40]` with no mapping). An extra String=3 here shifted Name/list
// types by one and made keybindings spawn the IntList selector instead of the
// keybinding selector.
enum class EConfigVarType : uint8_t
{
    Bool = 0,
    Int = 1,
    Float = 2,
    Name = 3,
    IntList = 4,
    FloatList = 5,
    StringList = 6,
    NameList = 7,
    Button = 8,
};

enum class EConfigVarUpdatePolicy : uint8_t
{
    Disabled = 0,
    Immediately = 1,
    ConfirmationRequired = 2,
    RestartRequired = 3,
    LoadLastCheckpointRequired = 4,
};

enum class EConfigVarImportPolicy : uint8_t
{
    RestoreOnLoad = 0,
    Ignore = 1,
};

class RuntimeSettingsVar
{
public:
    union Flags
    {
        uint32_t raw;
        struct
        {
            uint32_t isInPreGame : 1;            // bit 0 (the game uses it for IsInGame too)
            uint32_t canBeRestoredToDefault : 1; // bit 1 (unproven; plugin-internal)
            uint32_t isVisible : 1;              // bit 2
            uint32_t isPlatformSpecific : 1;     // bit 3
            uint32_t isDynamic : 1;              // bit 4
            uint32_t unk5 : 1;                   // bit 5
            uint32_t isInitialized : 1;          // bit 6
            uint32_t listHasDisplayValues : 1;   // bit 7
            uint32_t unk8 : 3;                   // bits 8-10
            uint32_t isDisabled : 1;             // bit 11
            uint32_t isSubOption : 1;            // bit 12
            uint32_t unk13 : 19;                 // bits 13-31
        };
    };

    RuntimeSettingsVar() = default;
    virtual ~RuntimeSettingsVar() = default;

    // The game's implementation ignores `this` and returns the static type
    // object at image-relative 0x84e63b0 (1:0x1c62bd0). Keep the same vtable
    // slot; returning null would break any caller that inspects the type.
    virtual void* GetType()
    {
        return reinterpret_cast<void*>(RED4ext::RelocBase::GetImageBase() + 0x84e63b0);
    }

    virtual bool WasModifiedSinceLastSave() { return false; }
    virtual bool HasChange() { return false; }
    virtual bool IsDefault() { return true; }
    virtual bool RestoreDefault(uint8_t) { return false; }
    virtual void SetRequestedValue(void*) {}
    virtual void AcceptChange() {}
    virtual void RejectChange() {}
    virtual void MarkAsSaved() {}
    virtual void LoadValue(void*) {}

    CName name{};                                   // 0x08
    CName groupPath{};                              // 0x10
    CName displayName{};                            // 0x18
    DynArray<CName> displayNameKeys{};              // 0x20 (data) / 0x2c (size)
    CName description{};                            // 0x30
    CName warning{};                                // 0x38
    EConfigVarType type = EConfigVarType::Bool;     // 0x40
    EConfigVarUpdatePolicy updatePolicy = EConfigVarUpdatePolicy::Disabled; // 0x41
    EConfigVarImportPolicy importPolicy = EConfigVarImportPolicy::RestoreOnLoad; // 0x42
    uint8_t unk43 = 0;                              // 0x43
    union
    {
        uint32_t flags = 0;                         // 0x44
        Flags bitfield;
    };
    uint32_t order = 0;                             // 0x48
    uint8_t reason = 0;                             // 0x4c
    uint8_t unk4d = 0;                              // 0x4d
    uint16_t unk4e = 0;                             // 0x4e
    uint32_t refCount = 0;                          // 0x50
};

RED4EXT_ASSERT_SIZE(RuntimeSettingsVar, 0x58);
} // namespace user
using userRuntimeSettingsVar = user::RuntimeSettingsVar;
} // namespace RED4ext
