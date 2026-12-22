// macwall_observer Control.mm: the background thread. Once a second it polls for
// profile.request next to the dylib (arming a capture and deleting the request),
// drops the profiling hooks when the capture's last frame has closed, and writes
// live.json from the telemetry rings.

#import <Foundation/Foundation.h>

#include "Perf.hpp"

#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <mutex>
#include <string>
#include <thread>

namespace
{

std::mutex g_controlMutex;
std::condition_variable g_controlCv;
bool g_stop = false;              // guarded by g_controlMutex
std::thread g_controlThread;      // guarded by g_controlMutex
bool g_requestPendingLogged = false; // control thread only

std::string RequestPath()
{
    return mwobs::PluginDir() + "/profile.request";
}

bool RequestPresent()
{
    FILE* file = std::fopen(RequestPath().c_str(), "rb");
    if (!file)
        return false;
    std::fclose(file);
    return true;
}

void RemoveRequest()
{
    std::remove(RequestPath().c_str());
}

void Tick(bool& aProfileOnStart)
{
    const bool requested = RequestPresent();
    const bool wantArm = requested || aProfileOnStart;

    if (wantArm && (mwobs::ProfileIsArmed() || mwobs::ProfileIsActive()))
    {
        // A capture is already running or has not been disarmed yet: leave the request
        // file in place for the next idle tick instead of consuming and dropping it.
        if (requested && !g_requestPendingLogged)
        {
            g_requestPendingLogged = true;
            mwobs::Log("profile request kept: a capture is already armed; it will be honoured after this capture ends");
        }
    }
    else if (wantArm)
    {
        if (mwobs::InstallProfilingHooks())
        {
            mwobs::ProfileBeginArm(mwobs::GetConfig().profileFrames);
            if (requested)
                RemoveRequest();
            g_requestPendingLogged = false;
        }
        else
        {
            mwobs::Warn("profile request ignored: profiling hooks could not be installed");
            if (requested)
                RemoveRequest();
            g_requestPendingLogged = false;
        }
    }
    aProfileOnStart = false;

    if (mwobs::ProfileTakeUnhookRequest())
    {
        mwobs::UninstallProfilingHooks();
        mwobs::ProfileEndArm();
    }

    mwobs::TelemetryWriteLive();
}

void ControlThread()
{
    bool profileOnStart = mwobs::GetConfig().profileOnStart;
    for (;;)
    {
        @autoreleasepool
        {
            Tick(profileOnStart);
        }
        const auto nextTick = std::chrono::steady_clock::now() + std::chrono::seconds(1);
        std::unique_lock<std::mutex> lock(g_controlMutex);
        if (g_controlCv.wait_until(lock, nextTick, [] { return g_stop; }))
            break;
    }
}

} // namespace

namespace mwobs
{

void ControlStart()
{
    {
        std::lock_guard<std::mutex> lock(g_controlMutex);
        if (g_controlThread.joinable())
            return;
        g_stop = false;
        g_controlThread = std::thread(&ControlThread);
    }
    Log("control thread started (1 Hz: live.json, profile.request%s)",
        GetConfig().profileOnStart ? ", profile_on_start armed" : "");
}

void ControlStop()
{
    std::thread worker;
    {
        std::lock_guard<std::mutex> lock(g_controlMutex);
        g_stop = true;
        worker = std::move(g_controlThread);
    }
    g_controlCv.notify_all();
    if (worker.joinable())
        worker.join();
}

} // namespace mwobs
