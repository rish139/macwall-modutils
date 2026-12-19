#include "ActionNameEx.hpp"
// RedLib's RTTI_EXPAND_CLASS specialization only defines the descriptor. The
// static describe registrar lives in Red::ClassExpansion<...>; instantiate it
// or the native ToName method never reaches CRTTISystem and the redscript
// @addMethod fails at load.
template struct Red::ClassExpansion<Red::ink::ActionName, Red::Scope::For<ActionNameEx>()>;
