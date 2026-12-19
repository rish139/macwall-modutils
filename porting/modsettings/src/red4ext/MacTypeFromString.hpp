#pragma once

#include <cstdint>
#include <RED4ext/CString.hpp>
#include <RED4ext/RTTITypes.hpp>

namespace ModSettings {

// Parse text into a value of an RTTI type through the game's own FromString.
//
// macOS: the game's IType::FromString (vtable +0x78 under the Itanium ABI, where
// the destructor takes two slots) takes the text by value as (const char*,
// uint32_t length) in x2/x3, not as a CString&. Evidence on Epic 2.5.0
// (C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6): CEnum::FromString at 1:0x1a051bc
// stores x2/x3 as a {ptr, len} pair, strips the "Enum." prefix, then FNV-1a
// hashes `len` bytes (loop at 1:0x1a05284). WisperingtoYou/cp2077-macos-modkit
// documents the same signature for Steam 2.3.1.
//
// Calling it through the SDK's Windows signature passed &CString in x2 and left
// whatever was in x3 as the length. Measured on 2026-12-17: Mod Settings'
// ProcessScriptData spent the whole ~90 s first tick inside that hash loop
// (Dark Future installed), close to the engine watchdog's ~120 s limit, and the
// same call ran off mapped memory into the SIGBUS fixed earlier for enums only.
inline bool TypeFromString(const RED4ext::CBaseRTTIType* aType, void* aInstance,
                           const RED4ext::CString& aText) {
  if (!aType || !aInstance)
    return false;
#ifdef __APPLE__
  using FromStringFn = bool (*)(const RED4ext::CBaseRTTIType*, void*, const char*, uint32_t);
  constexpr size_t kFromStringSlot = 0x78; // the slot the SDK's virtual call already uses
  auto vtable = *reinterpret_cast<const uintptr_t* const*>(aType);
  auto fn = reinterpret_cast<FromStringFn>(vtable[kFromStringSlot / sizeof(uintptr_t)]);
  return fn(aType, aInstance, aText.c_str(), aText.Length());
#else
  return aType->FromString(aInstance, aText);
#endif
}

} // namespace ModSettings
