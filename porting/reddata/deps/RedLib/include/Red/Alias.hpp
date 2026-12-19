#pragma once

namespace Red
{
using namespace RED4ext;

// macOS: <MacTypes.h> (pulled in by <mach-o/dyld.h> in the macOS RED4ext SDK) declares a global
// `typedef Ptr* Handle`, which makes an unqualified `Handle<T>` inside namespace Red ambiguous.
// Naming the RED4ext template explicitly in this namespace hides the global typedef.
using RED4ext::Handle;

template<typename T>
using ResourceTokenPtr = SharedPtr<ResourceToken<T>>; // TODO: Move to SDK
}

namespace Red::Detail
{
using namespace RED4ext::Detail;
}
