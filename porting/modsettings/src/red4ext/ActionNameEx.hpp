#pragma once

#include <RED4ext/Common.hpp>
#include <RED4ext/RED4ext.hpp>
#include <RED4ext/Scripting/Natives/Generated/ink/ActionName.hpp>
#include <RedLib.hpp>

struct ActionNameEx : Red::ink::ActionName
{
    Red::CName ToName()
    {
        // The macOS generated ink::ActionName keeps 0x40 opaque; the game's
        // action name CName lives there (the Windows SDK named it `name`).
        return *reinterpret_cast<Red::CName*>(reinterpret_cast<uint8_t*>(this) + 0x40);
    }
};

RTTI_EXPAND_CLASS(Red::ink::ActionName, ActionNameEx, {
    RTTI_METHOD(ToName);
});