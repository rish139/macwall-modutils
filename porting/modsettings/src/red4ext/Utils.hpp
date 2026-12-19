#pragma once
#include <filesystem>

namespace Utils
{
//void CreateLogger();
std::filesystem::path GetRootDir();
// macOS: the folder holding this dylib (red4ext/plugins/mod_settings), via dladdr.
std::filesystem::path GetPluginDir();
std::wstring ToWString(const char* aText);
}

#include "RED4ext/CName.hpp"
#include <RED4ext/RED4ext.hpp>
#include "MacTypeFromString.hpp"

// The Windows build gets RTTITYPE from jackhumbert's SDK fork; the macOS SDK has
// UniversalRelocPtr instead. RTTITYPE(hash) must yield CBaseRTTIType*.
#ifndef RTTITYPE
#define RTTITYPE(hash) (RED4ext::UniversalRelocPtr<RED4ext::CBaseRTTIType>(hash).GetAddr())
#endif

template<typename T>
static void RedTypeFromString(T * pointer, const RED4ext::CString& str) {

}

template<> void RedTypeFromString<bool>(bool * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3443526637), pointer, str);
}

template<> void RedTypeFromString<int8_t>(int8_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3415542724), pointer, str);
}

template<> void RedTypeFromString<int16_t>(int16_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3592162291), pointer, str);
}

template<> void RedTypeFromString<int32_t>(int32_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3590851569), pointer, str);
}

template<> void RedTypeFromString<int64_t>(int64_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3594652662), pointer, str);
}

template<> void RedTypeFromString<uint8_t>(uint8_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3648392249), pointer, str);
}

template<> void RedTypeFromString<uint16_t>(uint16_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3832679528), pointer, str);
}

template<> void RedTypeFromString<uint32_t>(uint32_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3831368806), pointer, str);
}

template<> void RedTypeFromString<uint64_t>(uint64_t * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3835169899), pointer, str);
}

template<> void RedTypeFromString<float>(float * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3665562711), pointer, str);
}

template<> void RedTypeFromString<double>(double * pointer, const RED4ext::CString& str) {
  RED4ext::RawBuffer buffer;
  buffer.data = (void*)str.c_str();
  buffer.size = str.length;
  ModSettings::TypeFromString(RTTITYPE(3892120764), pointer, str);
}

template<> void RedTypeFromString<RED4ext::CName>(RED4ext::CName * pointer, const RED4ext::CString& str) {
  *pointer = RED4ext::CNamePool::Add(str.c_str());
}

inline RED4ext::CBaseRTTIType* ToType(const RED4ext::CName name) {
  return RED4ext::CRTTISystem::Get()->GetType(name);
}

inline RED4ext::CClass* ToClass(const RED4ext::CName name) {
  return RED4ext::CRTTISystem::Get()->GetClass(name);
}
