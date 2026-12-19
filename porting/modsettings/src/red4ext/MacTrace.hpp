#pragma once

#include <cstdarg>
#include <cstdio>

namespace ModSettings {

// macOS diagnostics: one "[ms] ..." line on stdout, flushed at once.
// The RED4ext loader on this install drops plugin logger output (no Mod Settings
// line has ever reached red4ext/logs), and the game's stdout is what the modkit
// launchers capture (out/launch-*.log, out/play-*.log). Keep lines short; this
// runs on the game thread.
inline void MacTrace(const char* aFormat, ...) {
  std::fputs("[ms] ", stdout);
  va_list args;
  va_start(args, aFormat);
  std::vfprintf(stdout, aFormat, args);
  va_end(args);
  std::fputc('\n', stdout);
  std::fflush(stdout);
}

// Value formatting for traces of RuntimeVariable<T>.
inline const char* MacTraceBool(bool aValue) { return aValue ? "true" : "false"; }

} // namespace ModSettings
