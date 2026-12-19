#import <AppKit/AppKit.h>

#include "ProcessState.hpp"

namespace
{
// Retained for the process lifetime; beginActivityWithOptions: is documented
// to run until the matching endActivity: is sent, which MacWall never does.
id g_noNapActivity = nil;
} // namespace

extern "C" bool macwall_is_frontmost(void)
{
    @autoreleasepool
    {
        NSRunningApplication* app = [NSRunningApplication currentApplication];
        return app != nil && [app isActive];
    }
}

extern "C" bool macwall_begin_no_nap(void)
{
    @autoreleasepool
    {
        if (g_noNapActivity != nil)
            return true;

        NSProcessInfo* info = [NSProcessInfo processInfo];
        if (info == nil)
            return false;

        id activity = [info beginActivityWithOptions:NSActivityUserInitiatedAllowingIdleSystemSleep
                                              reason:@"macwall-gateway no-nap"];
        if (activity == nil)
            return false;

        g_noNapActivity = [activity retain];
        return true;
    }
}
