#pragma once

extern "C" {
// True when this process is the macOS frontmost application. Called from the
// watchdog thread, so each implementation uses its own autorelease pool.
bool macwall_is_frontmost(void);

// Begin one process-lifetime NSProcessInfo activity that prevents App Nap
// throttling (NSActivityUserInitiatedAllowingIdleSystemSleep). The
// activity id is retained and never ended. Returns true when active.
bool macwall_begin_no_nap(void);
}
