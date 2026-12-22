// Lifecycle tests for macwall_observer:
//  1. a profile.request created while a capture is active is kept and honoured after
//     the capture ends (Control.mm request handling);
//  2. ControlStart/ControlStop join cleanly and ProfileShutdown cancels a pending
//     watchdog + drains the resolve queue quickly (unload lifetime).
// No Metal work is encoded: frames are driven directly through ProfileOnPresent.
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <unistd.h>

#include "../src/Perf.hpp"

namespace mwobs {
bool InstallCheapHooks();
void UninstallCheapHooks();
void ControlStart();
void ControlStop();
void ProfileEndArm();
void ProfileShutdown();
}

static bool FileExists(const std::string& aPath)
{
    FILE* f = fopen(aPath.c_str(), "rb");
    if (!f)
        return false;
    fclose(f);
    return true;
}

static void Touch(const std::string& aPath)
{
    FILE* f = fopen(aPath.c_str(), "w");
    if (f)
        fclose(f);
}

static bool WaitFor(bool (*aPred)(), int aMaxMs)
{
    for (int i = 0; i < aMaxMs; i += 50)
    {
        if (aPred())
            return true;
        usleep(50 * 1000);
    }
    return aPred();
}

static bool Armed() { return mwobs::ProfileIsArmed(); }
static std::string s_requestPath;
static bool RequestGone() { return !FileExists(s_requestPath); }
static bool RequestGoneAndArmed() { return !FileExists(s_requestPath) && mwobs::ProfileIsArmed(); }

int main(int argc, char** argv)
{
    @autoreleasepool
    {
        const std::string dir = argc > 1 ? argv[1] : "/tmp";
        s_requestPath = dir + "/profile.request";
        std::remove(s_requestPath.c_str());
        mwobs::SetPluginDir(dir);
        mwobs::Config config;
        config.profileFrames = 2;
        mwobs::SetConfig(config);

        if (!mwobs::InstallCheapHooks())
        {
            fprintf(stderr, "cheap hooks failed\n");
            return 2;
        }
        mwobs::ControlStart();

        // --- 1. request during an active capture is kept, then honoured -----------
        Touch(s_requestPath);
        if (!WaitFor(Armed, 4000))
        {
            fprintf(stderr, "capture did not arm from profile.request\n");
            return 2;
        }
        if (!WaitFor(RequestGone, 1000))
        {
            fprintf(stderr, "consumed request was not deleted\n");
            return 2;
        }

        double t = CACurrentMediaTime();
        mwobs::ProfileOnPresent(t, -1.0);       // opens frame 0
        mwobs::ProfileOnPresent(t + 0.016, 16.0); // closes frame 0, opens frame 1
        if (!mwobs::ProfileIsActive())
        {
            fprintf(stderr, "capture is not active after two presents\n");
            return 2;
        }

        Touch(s_requestPath);
        usleep(1300 * 1000); // at least one control tick while the capture is active
        if (!FileExists(s_requestPath))
        {
            fprintf(stderr, "request during an active capture was deleted\n");
            return 2;
        }
        if (!mwobs::ProfileIsArmed())
        {
            fprintf(stderr, "capture disarmed unexpectedly while active\n");
            return 2;
        }

        // Finish the capture: the pending request must arm the next one.
        mwobs::ProfileOnPresent(t + 0.032, 16.0);
        if (!WaitFor(RequestGoneAndArmed, 6000))
        {
            fprintf(stderr, "pending request was not honoured after the capture ended\n");
            return 2;
        }
        printf("lifecycle: pending request honoured\n");

        mwobs::UninstallCheapHooks();
        mwobs::ProfileEndArm();
        mwobs::ControlStop();
        mwobs::ProfileShutdown();

        // --- 2. control stop joins, shutdown cancels a pending watchdog -----------
        mwobs::ControlStart();
        usleep(100 * 1000);
        mwobs::ProfileBeginArm(1);
        double t2 = CACurrentMediaTime();
        mwobs::ProfileOnPresent(t2, -1.0);        // opens frame 0
        mwobs::ProfileOnPresent(t2 + 0.016, 16.0); // closes frame 0 -> watchdog pending (3 s)

        const double stopStart = CACurrentMediaTime();
        mwobs::ControlStop();
        const double stopMs = (CACurrentMediaTime() - stopStart) * 1000.0;
        const double shutdownStart = CACurrentMediaTime();
        mwobs::ProfileShutdown();
        const double shutdownMs = (CACurrentMediaTime() - shutdownStart) * 1000.0;
        printf("lifecycle: stop=%.1fms shutdown=%.1fms\n", stopMs, shutdownMs);
        if (stopMs > 1000.0 || shutdownMs > 1000.0)
        {
            fprintf(stderr, "stop/shutdown blocked (watchdog not cancelled or thread not joined)\n");
            return 2;
        }
        if (mwobs::ProfileIsArmed())
        {
            fprintf(stderr, "still armed after shutdown\n");
            return 2;
        }
        // Idempotent repeat calls (nothing started / nothing armed): must not block.
        mwobs::ControlStop();
        mwobs::ProfileShutdown();
        usleep(200 * 1000);
        printf("lifecycle ok\n");
    }
    return 0;
}
