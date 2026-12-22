#pragma once

// Shared declarations for macwall_observer. Main.cpp (pure C++), Hooks.mm, Telemetry.mm,
// Profile.mm and Control.mm only meet here; no Objective-C type crosses this header.

#include <atomic>
#include <cstdint>
#include <string>

namespace mwobs
{

struct Config
{
    bool enabled = true;
    bool telemetry = true;
    int profileFrames = 60;
    bool profileOnStart = false;
    // Experiment (v0.4, opt-in, default off): the game creates its MetalFX frame interpolator
    // without a motion format and binds its depth texture as "motion", so MetalFX estimates
    // optical flow itself every real frame (~4.7 ms on M1 Max). When true, the interpolator is
    // created with the attached upscaler's motion format and is given the upscaler's motion
    // vectors on every encode. Measured to save no GPU time (MetalFX still estimates flow);
    // this is an experiment, not an optimization.
    bool fgMotionFromScaler = false;
};

// The game image UUID this plugin is allowed to attach to (Cyberpunk 2077 2.5.0 Epic).
constexpr const char* kGameUuidText = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6";

// Main.cpp owns these.
void SetPluginDir(const std::string& aDir);
const std::string& PluginDir();
void SetConfig(const Config& aConfig);
const Config& GetConfig();

// RED4ext logger when loaded, always mirrored to stdout/stderr as "[mwobs] ...".
void Log(const char* aFormat, ...) __attribute__((format(printf, 1, 2)));
void Warn(const char* aFormat, ...) __attribute__((format(printf, 1, 2)));

// --- Hooks.mm -------------------------------------------------------------------
// InstallCheapHooks discovers the private driver classes on the game's device and
// swizzles the always-on telemetry path (commit + present). Profiling hooks are
// installed only while a capture is armed and dropped again once it finishes.
bool InstallCheapHooks();
void UninstallCheapHooks();
bool InstallProfilingHooks();
void UninstallProfilingHooks();
// v0.4 experiment counters: interpolators created with the motion format, encodes given
// the upscaler's motion vectors, encodes given the zero-motion fallback.
void MotionFixCounters(uint64_t& aPatchedInterpolators, uint64_t& aSubstituted, uint64_t& aFallback);

// --- Telemetry.mm ---------------------------------------------------------------
uint64_t TelemetryCurrentFrame();
double TelemetryNotePresent(double aNow);
void TelemetryNoteCommit(void* aCb, uint64_t aFrame);
void TelemetryWriteLive();
void TelemetrySetLastProfile(const std::string& aPath);

// --- Profile.mm -----------------------------------------------------------------
void ProfileSetMetalDevice(void* aDevice, void* aTimestampCounterSet, bool aStageBoundary);
void ProfileBeginArm(int aFrames);
void ProfileEndArm();
void ProfileOnPresent(double aNow, double aIntervalMs);
bool ProfileIsArmed();
bool ProfileIsActive();
bool ProfileTakeUnhookRequest();
void ProfileShutdown();

// --- Control.mm -----------------------------------------------------------------
void ControlStart();
void ControlStop();

} // namespace mwobs
