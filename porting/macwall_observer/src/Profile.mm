// macwall_observer Profile.mm: the armed pass capture. Owns the capture session, the
// encoder/CB records, the MTLCounterSampleBuffer pool, counter resolution (off the
// GPU completion thread, on a serial queue) and the profile JSON writer.
//
// The stage-boundary sampling layout (render passes: vertex start/end + fragment
// start/end; compute/blit/accel/resource-state: encoder start/end), the timestamp
// validation against each command buffer's GPUStartTime..GPUEndTime window and the
// 1 ns/tick conversion follow cp2077-metalfx-denoiser MetalTrace.mm (MIT, Cyberpunk 2077 macOS Modding Community)
// and VXpro's shims/vxprof.m.

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <QuartzCore/QuartzCore.h>

#include <dispatch/dispatch.h>
#include <mach/mach_time.h>
#include <sys/stat.h>

#include "Perf.hpp"
#include "Capture.hpp"
#include "Json.hpp"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <time.h>
#include <utility>
#include <vector>

namespace
{
using namespace mwobs;

constexpr uint32_t kSamplesPerBuffer = 4096; // the most a sample buffer holds (32 KiB)
constexpr uint32_t kMaxSampleBuffersPerFrame = 8;
constexpr double kResolveTimeoutSeconds = 3.0;

enum class ArmState
{
    Idle,
    WaitingForPresent,
    Capturing,
    Done,
};

} // namespace

namespace mwobs
{

struct CaptureSession
{
    int wantedFrames = 0;
    std::string counterMode;
    std::mutex mutex; // guards frames/notes/done/written
    std::vector<std::shared_ptr<FrameCapture>> frames;
    std::vector<std::string> notes;
    std::atomic<int> resolvedFrames{0};
    bool done = false;
    bool written = false;
    bool timedOut = false;
    int resolvedAtTimeout = 0;
    uint64_t calCpu = 0;
    uint64_t calGpu = 0;
    uint32_t timebaseNumer = 0;
    uint32_t timebaseDenom = 0;
};

} // namespace mwobs

namespace
{
using namespace mwobs;

id<MTLDevice> g_metalDevice = nil;
id<MTLCounterSet> g_counterSet = nil;
std::atomic<bool> g_stageBoundary{false};
std::atomic<bool> g_sbCreateFailed{false};

std::mutex g_stateMutex;
ArmState g_state = ArmState::Idle;
std::shared_ptr<CaptureSession> g_session;
std::shared_ptr<FrameCapture> g_current;
std::atomic<bool> g_active{false};
std::atomic<bool> g_armed{false};
std::atomic<bool> g_unhookRequested{false};
dispatch_queue_t g_queue = nullptr;
std::atomic<bool> g_shuttingDown{false};
std::vector<dispatch_source_t> g_watchdogTimers;

std::mutex g_poolMutex;
std::vector<id<MTLCounterSampleBuffer>> g_pool;

void EnsureQueue()
{
    if (!g_queue)
        g_queue = dispatch_queue_create("macwall.observer.resolve", DISPATCH_QUEUE_SERIAL);
}

id<MTLCounterSampleBuffer> AcquireSampleBuffer()
{
    {
        std::lock_guard<std::mutex> lock(g_poolMutex);
        if (!g_pool.empty())
        {
            id<MTLCounterSampleBuffer> buffer = g_pool.back();
            g_pool.pop_back();
            return buffer;
        }
    }
    if (!g_metalDevice || !g_counterSet)
        return nil;

    id<MTLCounterSampleBuffer> buffer = nil;
    @autoreleasepool
    {
        MTLCounterSampleBufferDescriptor* desc = [[MTLCounterSampleBufferDescriptor alloc] init];
        desc.counterSet = g_counterSet;
        desc.sampleCount = kSamplesPerBuffer;
        desc.storageMode = MTLStorageModeShared;
        desc.label = @"macwall_observer";
        NSError* error = nil;
        buffer = [g_metalDevice newCounterSampleBufferWithDescriptor:desc error:&error];
        if (!buffer)
        {
            if (!g_sbCreateFailed.exchange(true))
            {
                Warn("newCounterSampleBufferWithDescriptor failed: %s",
                     error ? error.localizedDescription.UTF8String : "unknown");
            }
        }
        [desc release];
    }
    return buffer;
}

void ReturnSampleBuffer(id<MTLCounterSampleBuffer> aBuffer)
{
    if (!aBuffer)
        return;
    std::lock_guard<std::mutex> lock(g_poolMutex);
    g_pool.push_back(aBuffer);
}

// Abandons a frame that will never resolve (capture timeout or shutdown): marks it
// resolved so no completion can mutate it afterwards and returns its sample buffers
// to the pool.
void AbandonFrame(const std::shared_ptr<FrameCapture>& aFrame)
{
    if (!aFrame)
        return;
    std::vector<id<MTLCounterSampleBuffer>> buffers;
    {
        std::lock_guard<std::mutex> lock(aFrame->mutex);
        if (aFrame->resolved.exchange(true, std::memory_order_acq_rel))
            return;
        for (const SampleBufferUse& use : aFrame->sampleBuffers)
        {
            if (use.sampleBuffer)
                buffers.push_back((id<MTLCounterSampleBuffer>)use.sampleBuffer);
        }
        aFrame->sampleBuffers.clear();
    }
    for (id<MTLCounterSampleBuffer> buffer : buffers)
        ReturnSampleBuffer(buffer);
}

// Caller must not hold session->mutex.
void AbandonUnresolvedFrames(const std::shared_ptr<CaptureSession>& aSession)
{
    if (!aSession)
        return;
    std::vector<std::shared_ptr<FrameCapture>> frames;
    {
        std::lock_guard<std::mutex> lock(aSession->mutex);
        frames = aSession->frames;
    }
    for (const auto& frame : frames)
        AbandonFrame(frame);
}

void ReleasePool()
{
    std::vector<id<MTLCounterSampleBuffer>> buffers;
    {
        std::lock_guard<std::mutex> lock(g_poolMutex);
        buffers.swap(g_pool);
    }
    for (id<MTLCounterSampleBuffer> buffer : buffers)
        [buffer release];
}

bool WriteFileAtomic(const std::string& aPath, const std::string& aBody)
{
    const std::string tmp = aPath + ".tmp";
    FILE* file = std::fopen(tmp.c_str(), "wb");
    if (!file)
        return false;
    const size_t written = std::fwrite(aBody.data(), 1, aBody.size(), file);
    const bool closed = std::fclose(file) == 0;
    if (written != aBody.size() || !closed)
    {
        std::remove(tmp.c_str());
        return false;
    }
    if (std::rename(tmp.c_str(), aPath.c_str()) != 0)
    {
        std::remove(tmp.c_str());
        return false;
    }
    return true;
}

// Caller holds session->mutex.
bool MaybeMarkWriteLocked(CaptureSession& aSession)
{
    if (!aSession.done || aSession.written)
        return false;
    if (aSession.resolvedFrames.load(std::memory_order_relaxed) < aSession.wantedFrames)
        return false;
    aSession.written = true;
    return true;
}

std::string BuildProfileJson(const std::shared_ptr<CaptureSession>& aSession)
{
    std::vector<std::shared_ptr<FrameCapture>> frames;
    std::vector<std::string> notes;
    std::string counterMode;
    bool timedOut = false;
    int resolvedAtTimeout = 0;
    uint64_t calCpu = 0;
    uint64_t calGpu = 0;
    uint32_t tbNumer = 0;
    uint32_t tbDenom = 0;
    {
        std::lock_guard<std::mutex> lock(aSession->mutex);
        frames = aSession->frames;
        notes = aSession->notes;
        counterMode = aSession->counterMode;
        timedOut = aSession->timedOut;
        resolvedAtTimeout = aSession->resolvedAtTimeout;
        calCpu = aSession->calCpu;
        calGpu = aSession->calGpu;
        tbNumer = aSession->timebaseNumer;
        tbDenom = aSession->timebaseDenom;
    }

    bool anyTruncated = false;
    int invalidTimings = 0;
    size_t totalEncoders = 0;
    for (const auto& frame : frames)
    {
        std::lock_guard<std::mutex> frameLock(frame->mutex);
        anyTruncated = anyTruncated || frame->truncatedEncoders;
        totalEncoders += frame->encoders.size();
        for (const auto& up : frame->encoders)
        {
            if (up->timingInvalid)
                ++invalidTimings;
        }
    }
    if (anyTruncated)
        notes.push_back("a frame exceeded the " + std::to_string(kMaxEncodersPerFrame) +
                        "-encoder capture cap; extra encoders were omitted");
    if (invalidTimings > 0)
        notes.push_back(std::to_string(invalidTimings) +
                        " encoder timings failed the command-buffer window check and are reported as null");
    if (timedOut)
        notes.push_back("capture timed out after " + std::to_string(kResolveTimeoutSeconds) +
                        " s waiting for command buffer completions; " + std::to_string(resolvedAtTimeout) + " of " +
                        std::to_string(aSession->wantedFrames) +
                        " frames resolved (frames without completed command buffers have null timings)");
    if (g_sbCreateFailed.load())
        notes.push_back("at least one MTLCounterSampleBuffer could not be created; encoders without samples are "
                        "reported without timing");

    std::string out;
    out.reserve(1 << 20);
    out += '{';
    JsonAppendStringField(out, "schema", "macwall.observer.profile.v1");
    JsonAppendStringField(out, "game_uuid", kGameUuidText);
    JsonAppendStringField(out, "counter_mode", counterMode);

    // Calibration from [device sampleTimestamps:gpuTimestamp:]: kept in the document so
    // the GPU timestamp clock can be cross-checked against the host clock.
    out += "\"calibration\":{";
    JsonAppendIntField(out, "cpu_start", static_cast<long long>(calCpu));
    JsonAppendIntField(out, "gpu_start", static_cast<long long>(calGpu));
    JsonAppendIntField(out, "timebase_numer", static_cast<long long>(tbNumer));
    JsonAppendIntField(out, "timebase_denom", static_cast<long long>(tbDenom), false);
    out += "},";

    out += "\"notes\":[";
    for (size_t i = 0; i < notes.size(); ++i)
    {
        if (i)
            out += ',';
        JsonAppendQuoted(out, notes[i]);
    }
    out += "],\"frames\":[";

    for (size_t fi = 0; fi < frames.size(); ++fi)
    {
        FrameCapture* frame = frames[fi].get();
        // Snapshot the frame under its lock: a timed-out frame may still race with a late
        // command-buffer completion (blocked by ProfileCbCompleted's resolved check).
        std::lock_guard<std::mutex> frameLock(frame->mutex);
        if (fi)
            out += ',';

        // Frame origin: the earliest GPU timestamp of its timed command buffers and
        // valid encoder samples. All encoder and CB times are relative to it.
        bool haveOrigin = false;
        double origin = 0.0;
        for (const auto& up : frame->cbs)
        {
            CbInfo* cb = up.get();
            if (cb->timed.load())
            {
                const double start = cb->gpuStart;
                if (!haveOrigin || start < origin)
                {
                    origin = start;
                    haveOrigin = true;
                }
            }
        }
        for (const auto& up : frame->encoders)
        {
            EncoderInfo* e = up.get();
            if (!e->timingValid || e->sampleCount == 0)
                continue;
            const double start = static_cast<double>(e->samples[0]) * 1e-9;
            if (!haveOrigin || start < origin)
            {
                origin = start;
                haveOrigin = true;
            }
        }

        // Frame GPU busy: union of its command buffers' GPU intervals.
        std::vector<std::pair<double, double>> cbIntervals;
        for (const auto& up : frame->cbs)
        {
            CbInfo* cb = up.get();
            if (cb->timed.load())
                cbIntervals.emplace_back(cb->gpuStart, cb->gpuEnd);
        }
        double busyMs = 0.0;
        if (!cbIntervals.empty())
        {
            std::sort(cbIntervals.begin(), cbIntervals.end());
            double curStart = cbIntervals[0].first;
            double curEnd = cbIntervals[0].second;
            for (size_t i = 1; i < cbIntervals.size(); ++i)
            {
                if (cbIntervals[i].first > curEnd)
                {
                    busyMs += curEnd - curStart;
                    curStart = cbIntervals[i].first;
                    curEnd = cbIntervals[i].second;
                }
                else
                {
                    curEnd = std::max(curEnd, cbIntervals[i].second);
                }
            }
            busyMs += curEnd - curStart;
            busyMs *= 1000.0;
        }

        out += '{';
        JsonAppendIntField(out, "index", static_cast<long long>(frame->index));
        if (frame->presentIntervalMs > 0.0)
            JsonAppendDoubleField(out, "present_interval_ms", frame->presentIntervalMs, 3);
        else
            JsonAppendDoubleField(out, "present_interval_ms", NAN, 3);
        JsonAppendDoubleField(out, "gpu_busy_ms", busyMs, 3);

        out += "\"command_buffers\":[";
        for (size_t ci = 0; ci < frame->cbs.size(); ++ci)
        {
            if (ci)
                out += ',';
            CbInfo* cb = frame->cbs[ci].get();
            out += '{';
            JsonAppendIntField(out, "index", static_cast<long long>(cb->index));
            JsonAppendStringField(out, "label", cb->label);
            if (cb->timed.load() && haveOrigin)
            {
                JsonAppendDoubleField(out, "gpu_start_ms", (cb->gpuStart - origin) * 1000.0, 3);
                JsonAppendDoubleField(out, "gpu_end_ms", (cb->gpuEnd - origin) * 1000.0, 3);
                JsonAppendDoubleField(out, "gpu_ms", (cb->gpuEnd - cb->gpuStart) * 1000.0, 3, false);
            }
            else
            {
                JsonAppendDoubleField(out, "gpu_start_ms", NAN, 3);
                JsonAppendDoubleField(out, "gpu_end_ms", NAN, 3);
                JsonAppendDoubleField(out, "gpu_ms", NAN, 3, false);
            }
            out += '}';
        }
        out += "],\"encoders\":[";

        for (size_t ei = 0; ei < frame->encoders.size(); ++ei)
        {
            if (ei)
                out += ',';
            EncoderInfo* e = frame->encoders[ei].get();
            const std::string cbLabel =
                e->cbIndex < frame->cbs.size() ? frame->cbs[e->cbIndex]->label : std::string();
            out += '{';
            JsonAppendIntField(out, "index", static_cast<long long>(e->index));
            JsonAppendIntField(out, "cb_index", static_cast<long long>(e->cbIndex));
            JsonAppendStringField(out, "cb_label", cbLabel);
            JsonAppendStringField(out, "type", e->type);
            JsonAppendStringField(out, "label", e->label);

            out += "\"pipelines\":[";
            const uint32_t pipeCount = std::min<uint32_t>(e->pipelineCount.load(std::memory_order_relaxed), 3);
            for (uint32_t i = 0; i < pipeCount; ++i)
            {
                if (i)
                    out += ',';
                JsonAppendQuoted(out, e->pipelines[i]);
            }
            out += "],";
            JsonAppendIntField(out, "pipeline_sets",
                               static_cast<long long>(e->pipelineSets.load(std::memory_order_relaxed)));
            JsonAppendIntField(out, "draws", static_cast<long long>(e->draws.load(std::memory_order_relaxed)));
            JsonAppendIntField(out, "dispatches",
                               static_cast<long long>(e->dispatches.load(std::memory_order_relaxed)));

            out += "\"attachments\":[";
            for (size_t ai = 0; ai < e->attachments.size(); ++ai)
            {
                const AttachmentInfo& a = e->attachments[ai];
                if (ai)
                    out += ',';
                out += '{';
                JsonAppendStringField(out, "slot", a.slot);
                JsonAppendStringField(out, "pixel_format", a.pixelFormat);
                JsonAppendIntField(out, "pixel_format_id", static_cast<long long>(a.pixelFormatId));
                JsonAppendIntField(out, "width", static_cast<long long>(a.width));
                JsonAppendIntField(out, "height", static_cast<long long>(a.height));
                JsonAppendIntField(out, "sample_count", static_cast<long long>(a.sampleCount));
                JsonAppendStringField(out, "load_action", a.loadAction);
                JsonAppendStringField(out, "store_action", a.storeAction);
                char hash[32];
                std::snprintf(hash, sizeof(hash), "%016llx", static_cast<unsigned long long>(a.textureHash));
                JsonAppendStringField(out, "texture_hash", hash, false);
                out += '}';
            }
            out += "],";

            {
                // First dispatches of a compute encoder: [kind, gx, gy, gz, tx, ty, tz].
                const uint32_t nd = std::min<uint32_t>(e->dispatchDimCount.load(std::memory_order_acquire),
                                                       kMaxDispatchDims);
                if (nd)
                {
                    out += "\"dispatch_dims\":[";
                    for (uint32_t k = 0; k < nd; ++k)
                    {
                        const DispatchDims& d = e->dispatchDims[k];
                        char buf[160];
                        std::snprintf(buf, sizeof(buf), "%s[\"%s\",%u,%u,%u,%u,%u,%u]", k ? "," : "",
                                      d.kind == kDispatchGroups    ? "groups"
                                      : d.kind == kDispatchThreads ? "threads"
                                                                   : "indirect",
                                      d.groups[0], d.groups[1], d.groups[2], d.threads[0], d.threads[1],
                                      d.threads[2]);
                        out += buf;
                    }
                    out += "],";
                }
            }

            if (e->timingValid && e->sampleCount > 0 && haveOrigin)
            {
                const uint32_t last = e->sampleCount >= 4 ? 3 : 1;
                const double start = static_cast<double>(e->samples[0]) * 1e-9;
                const double end = static_cast<double>(e->samples[last]) * 1e-9;
                JsonAppendDoubleField(out, "gpu_start_ms", (start - origin) * 1000.0, 3);
                JsonAppendDoubleField(out, "gpu_end_ms", (end - origin) * 1000.0, 3);
                // Render passes carry four stage-boundary samples: vertex start/end and
                // fragment start/end. The gap between vertex end and fragment start is
                // tile binning / waiting, so the stage intervals separate shading work
                // from waiting better than the whole span does. Each stage is emitted
                // only when both of its samples survived the window check.
                if (e->sampleCount >= 4)
                {
                    auto stage = [&](const char* aStartKey, const char* aEndKey, uint64_t a0, uint64_t a1) {
                        if (a0 != 0 && a1 != 0 && a1 >= a0)
                        {
                            JsonAppendDoubleField(out, aStartKey, (static_cast<double>(a0) * 1e-9 - origin) * 1000.0, 3);
                            JsonAppendDoubleField(out, aEndKey, (static_cast<double>(a1) * 1e-9 - origin) * 1000.0, 3);
                        }
                    };
                    stage("vertex_start_ms", "vertex_end_ms", e->samples[0], e->samples[1]);
                    stage("fragment_start_ms", "fragment_end_ms", e->samples[2], e->samples[3]);
                }
                JsonAppendDoubleField(out, "gpu_ms", (end - start) * 1000.0, 3, false);
            }
            else
            {
                JsonAppendDoubleField(out, "gpu_start_ms", NAN, 3);
                JsonAppendDoubleField(out, "gpu_end_ms", NAN, 3);
                JsonAppendDoubleField(out, "gpu_ms", NAN, 3, false);
            }
            out += '}';
        }
        out += "]}";
    }
    out += "]}\n";
    (void)totalEncoders;
    return out;
}

void WriteProfile(const std::shared_ptr<CaptureSession>& aSession)
{
    @autoreleasepool
    {
        const std::string body = BuildProfileJson(aSession);
        const std::string dir = PluginDir() + "/profiles";
        ::mkdir(dir.c_str(), 0755);

        time_t now = ::time(nullptr);
        struct tm local{};
        ::localtime_r(&now, &local);
        char stamp[32];
        std::strftime(stamp, sizeof(stamp), "%Y%m%d-%H%M%S", &local);

        const std::string path = dir + "/profile-" + stamp + ".json";
        size_t encoderCount = 0;
        size_t frameCount = 0;
        std::string counterMode;
        {
            std::lock_guard<std::mutex> lock(aSession->mutex);
            frameCount = aSession->frames.size();
            counterMode = aSession->counterMode;
            for (const auto& frame : aSession->frames)
                encoderCount += frame->encoders.size();
        }
        if (!WriteFileAtomic(path, body))
        {
            Warn("cannot write profile %s", path.c_str());
            return;
        }
        TelemetrySetLastProfile(path);
        Log("profile written: %s (%zu frames, %zu encoders, counter_mode=%s)", path.c_str(), frameCount, encoderCount,
            counterMode.c_str());
    }
}

void ResolveFrame(const std::shared_ptr<CaptureSession>& aSession, const std::shared_ptr<FrameCapture>& aFrame)
{
    @autoreleasepool
    {
        if (!aSession || !aFrame)
            return;
        if (aFrame->resolved.exchange(true))
            return;

        // Steps 1-2 walk frame->encoders and sampleBuffers under the frame lock. Once
        // `resolved` is set, ProfileAddCb/ProfileAddEncoder/ProfileAllocSamples refuse
        // the frame (they check it under this same lock), so after this point the
        // frame's vectors are frozen and the profile writer can read them unlocked.
        // Lock order everywhere is session -> frame -> sample-buffer pool.
        std::unique_lock<std::mutex> frameLock(aFrame->mutex);

        // 1. Resolve every sample buffer of the frame and copy the timestamps into the
        //    encoder records. Buffers go back to the pool once resolved.
        for (size_t b = 0; b < aFrame->sampleBuffers.size(); ++b)
        {
            SampleBufferUse& use = aFrame->sampleBuffers[b];
            id<MTLCounterSampleBuffer> sampleBuffer = (id<MTLCounterSampleBuffer>)use.sampleBuffer;
            if (!sampleBuffer)
                continue;
            NSData* data = use.used ? [sampleBuffer resolveCounterRange:NSMakeRange(0, use.used)] : nil;
            const MTLCounterResultTimestamp* timestamps =
                data ? static_cast<const MTLCounterResultTimestamp*>(data.bytes) : nullptr;
            const size_t count = data ? data.length / sizeof(MTLCounterResultTimestamp) : 0;
            for (const auto& up : aFrame->encoders)
            {
                EncoderInfo* e = up.get();
                if (e->sampleBuffer != b || e->sampleCount == 0)
                    continue;
                for (uint32_t k = 0; k < e->sampleCount && k < 4; ++k)
                {
                    const uint32_t index = e->sampleBase + k;
                    e->samples[k] = (timestamps && index < count) ? timestamps[index].timestamp : 0;
                }
            }
            ReturnSampleBuffer(sampleBuffer);
        }
        aFrame->sampleBuffers.clear();

        // 2. Validate each encoder's samples against its command buffer's GPU window.
        //    GPUStartTime/GPUEndTime and the timestamp counters share a clock on the
        //    supported Apple GPUs; a sample outside the window is stale (a reused
        //    sample buffer slot from an earlier frame) and is dropped.
        for (const auto& up : aFrame->encoders)
        {
            EncoderInfo* e = up.get();
            e->timingValid = false;
            e->timingInvalid = false;
            if (e->sampleCount == 0)
                continue;
            CbInfo* cb = e->cbIndex < aFrame->cbs.size() ? aFrame->cbs[e->cbIndex].get() : nullptr;
            const bool haveCb = cb && cb->timed.load(std::memory_order_relaxed);
            const double lo = haveCb ? cb->gpuStart * 1e9 - 50000.0 : 0.0;
            const double hi = haveCb ? cb->gpuEnd * 1e9 + 50000.0 : 0.0;
            bool anyInvalid = false;
            for (uint32_t k = 0; k < e->sampleCount && k < 4; ++k)
            {
                const uint64_t value = e->samples[k];
                const bool valid = value != 0 && value != MTLCounterErrorValue &&
                                   (!haveCb || (static_cast<double>(value) >= lo && static_cast<double>(value) <= hi));
                if (!valid)
                {
                    e->samples[k] = 0;
                    anyInvalid = true;
                }
            }
            const uint32_t last = e->sampleCount >= 4 ? 3 : 1;
            const uint64_t start = e->samples[0];
            const uint64_t end = e->samples[last];
            if (start != 0 && end != 0 && end >= start)
                e->timingValid = true;
            else
                e->timingInvalid = anyInvalid || (start == 0 || end == 0);
        }

        frameLock.unlock();

        // 3. Advance the session; the last resolved frame of a finished capture writes
        //    the profile on this serial queue.
        bool write = false;
        {
            std::lock_guard<std::mutex> lock(aSession->mutex);
            aSession->resolvedFrames.fetch_add(1, std::memory_order_acq_rel);
            write = MaybeMarkWriteLocked(*aSession);
        }
        if (write)
        {
            // Capture a copy of the shared_ptr, not the reference parameter, in the block.
            std::shared_ptr<CaptureSession> sessionRef = aSession;
            dispatch_async(g_queue, ^{
              WriteProfile(sessionRef);
            });
        }
    }
}

} // namespace

namespace mwobs
{

void ProfileSetMetalDevice(void* aDevice, void* aTimestampCounterSet, bool aStageBoundary)
{
    g_metalDevice = (id<MTLDevice>)aDevice;
    g_counterSet = (id<MTLCounterSet>)aTimestampCounterSet;
    g_stageBoundary.store(aStageBoundary && g_counterSet != nil, std::memory_order_release);
}

bool ProfileCounterSamplingEnabled()
{
    return g_stageBoundary.load(std::memory_order_acquire);
}

std::shared_ptr<FrameCapture> ProfileCurrentFrame()
{
    if (!g_active.load(std::memory_order_acquire))
        return nullptr;
    std::lock_guard<std::mutex> lock(g_stateMutex);
    return g_current;
}

SampleAlloc ProfileAllocSamples(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCount)
{
    SampleAlloc out;
    if (!aFrame || aCount == 0)
        return out;
    std::lock_guard<std::mutex> lock(aFrame->mutex);
    if (aFrame->resolved.load(std::memory_order_acquire))
        return out; // a resolved frame is frozen (see ResolveFrame)
    if (aFrame->sampleBuffers.empty() ||
        aFrame->sampleBuffers.back().used + aCount > kSamplesPerBuffer)
    {
        if (aFrame->sampleBuffers.size() >= kMaxSampleBuffersPerFrame)
            return out;
        id<MTLCounterSampleBuffer> sampleBuffer = AcquireSampleBuffer();
        if (!sampleBuffer)
            return out;
        SampleBufferUse use;
        use.sampleBuffer = (void*)sampleBuffer;
        use.used = 0;
        aFrame->sampleBuffers.push_back(use);
    }
    SampleBufferUse& use = aFrame->sampleBuffers.back();
    out.ok = true;
    out.sampleBuffer = use.sampleBuffer;
    out.bufferIndex = static_cast<uint32_t>(aFrame->sampleBuffers.size() - 1);
    out.base = use.used;
    use.used += aCount;
    return out;
}

uint32_t ProfileAddCb(const std::shared_ptr<FrameCapture>& aFrame, const char* aLabel)
{
    if (!aFrame)
        return UINT32_MAX;
    std::lock_guard<std::mutex> lock(aFrame->mutex);
    if (aFrame->resolved.load(std::memory_order_acquire))
        return UINT32_MAX; // a resolved frame is frozen (see ResolveFrame)
    auto info = std::make_unique<CbInfo>();
    info->index = static_cast<uint32_t>(aFrame->cbs.size());
    info->label = aLabel ? aLabel : "";
    aFrame->cbs.push_back(std::move(info));
    aFrame->pendingCbs.fetch_add(1, std::memory_order_acq_rel);
    return static_cast<uint32_t>(aFrame->cbs.size() - 1);
}

uint32_t ProfileAddEncoder(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCbIndex, const char* aType,
                           const char* aLabel, const std::vector<AttachmentInfo>& aAttachments, bool aSampling,
                           uint32_t aBufferIndex, uint32_t aSampleBase, uint32_t aSampleCount,
                           EncoderInfo** aOutInfo)
{
    if (aOutInfo)
        *aOutInfo = nullptr;
    if (!aFrame)
        return UINT32_MAX;
    std::lock_guard<std::mutex> lock(aFrame->mutex);
    if (aFrame->resolved.load(std::memory_order_acquire))
        return UINT32_MAX; // a resolved frame is frozen (see ResolveFrame)
    if (aFrame->encoders.size() >= kMaxEncodersPerFrame)
    {
        aFrame->truncatedEncoders = true;
        return UINT32_MAX;
    }
    auto info = std::make_unique<EncoderInfo>();
    info->index = static_cast<uint32_t>(aFrame->encoders.size());
    info->cbIndex = aCbIndex;
    info->type = aType ? aType : "other";
    info->label = aLabel ? aLabel : "";
    if (aCbIndex < aFrame->cbs.size())
        info->cbLabel = aFrame->cbs[aCbIndex]->label;
    if (!aAttachments.empty())
        info->attachments = aAttachments;
    if (aSampling)
    {
        info->sampleBuffer = aBufferIndex;
        info->sampleBase = aSampleBase;
        info->sampleCount = aSampleCount;
    }
    const uint32_t index = info->index;
    EncoderInfo* raw = info.get(); // heap address stays put when the vector grows
    aFrame->encoders.push_back(std::move(info));
    if (aOutInfo)
        *aOutInfo = raw;
    return index;
}

void ProfileCbCompleted(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCbIndex, double aGpuStart,
                        double aGpuEnd)
{
    if (!aFrame || g_shuttingDown.load(std::memory_order_acquire))
        return;
    bool last = false;
    {
        std::lock_guard<std::mutex> lock(aFrame->mutex);
        // A resolved frame is frozen: a late completion after a capture timeout (or after
        // the timeout abandoned the frame) must not mutate it while the writer reads it.
        if (aFrame->resolved.load(std::memory_order_acquire))
            return;
        if (aCbIndex < aFrame->cbs.size())
        {
            CbInfo* cb = aFrame->cbs[aCbIndex].get();
            cb->gpuStart = aGpuStart;
            cb->gpuEnd = aGpuEnd;
            cb->timed.store(aGpuEnd > aGpuStart && aGpuStart > 0.0, std::memory_order_relaxed);
            cb->completed.store(true, std::memory_order_relaxed);
        }
        last = aFrame->pendingCbs.fetch_sub(1, std::memory_order_acq_rel) == 1;
    }
    if (!last || g_shuttingDown.load(std::memory_order_acquire))
        return;
    std::shared_ptr<CaptureSession> session = aFrame->session.lock();
    if (!session || !g_queue)
        return;
    // Capture a copy of the frame's shared_ptr (aFrame is a reference parameter: a block
    // would capture the reference itself and dangle by the time the queue runs it).
    std::shared_ptr<FrameCapture> frameRef = aFrame;
    dispatch_async(g_queue, ^{
      ResolveFrame(session, frameRef);
    });
}

void ProfileBeginArm(int aFrames)
{
    std::lock_guard<std::mutex> lock(g_stateMutex);
    if (g_state != ArmState::Idle)
        return;
    EnsureQueue();

    auto session = std::make_shared<CaptureSession>();
    session->wantedFrames = std::max(1, std::min(aFrames, 600));
    session->counterMode = g_stageBoundary.load(std::memory_order_acquire) ? "stage-boundary" : "cb-only";
    if (session->counterMode == "cb-only")
    {
        session->notes.push_back("stage-boundary counter sampling is unsupported on this device; encoder timings "
                                 "fall back to command-buffer level only");
    }
    @autoreleasepool
    {
        if (g_metalDevice)
        {
            MTLTimestamp cpu = 0;
            MTLTimestamp gpu = 0;
            [g_metalDevice sampleTimestamps:&cpu gpuTimestamp:&gpu];
            session->calCpu = static_cast<uint64_t>(cpu);
            session->calGpu = static_cast<uint64_t>(gpu);
        }
        mach_timebase_info_data_t timebase{};
        if (mach_timebase_info(&timebase) == KERN_SUCCESS)
        {
            session->timebaseNumer = timebase.numer;
            session->timebaseDenom = timebase.denom;
        }
    }
    session->notes.push_back(
        "Apple GPU timestamp counters are read at stage boundaries and converted at 1 ns/tick; sampleTimestamps "
        "calibration cpu=" +
        std::to_string(session->calCpu) + " gpu=" + std::to_string(session->calGpu) + " timebase=" +
        std::to_string(session->timebaseNumer) + "/" + std::to_string(session->timebaseDenom));

    g_session = session;
    g_current.reset();
    g_state = ArmState::WaitingForPresent;
    g_active.store(false, std::memory_order_release);
    g_unhookRequested.store(false, std::memory_order_release);
    g_armed.store(true, std::memory_order_release);
    Log("profile armed: waiting for the next frame boundary (%d frames, counter_mode=%s)", session->wantedFrames,
        session->counterMode.c_str());
}

void ProfileEndArm()
{
    std::lock_guard<std::mutex> lock(g_stateMutex);
    if (!g_armed.load(std::memory_order_relaxed) && g_state == ArmState::Idle)
        return;
    g_active.store(false, std::memory_order_release);
    g_armed.store(false, std::memory_order_release);
    g_unhookRequested.store(false, std::memory_order_release);
    g_current.reset();
    g_session.reset();
    g_state = ArmState::Idle;
    Log("profile disarmed: profiling hooks dropped, cheap path only");
}

void ProfileOnPresent(double aNow, double aIntervalMs)
{
    if (g_shuttingDown.load(std::memory_order_acquire))
        return;
    if (!g_active.load(std::memory_order_acquire) && !g_armed.load(std::memory_order_acquire))
        return;
    std::shared_ptr<CaptureSession> session;
    bool scheduleWrite = false;
    bool becameDone = false;
    {
        std::lock_guard<std::mutex> lock(g_stateMutex);
        if (g_state == ArmState::WaitingForPresent && g_session)
        {
            session = g_session;
            auto frame = std::make_shared<FrameCapture>();
            frame->index = 0;
            frame->session = session;
            {
                std::lock_guard<std::mutex> slock(session->mutex);
                session->frames.push_back(frame);
            }
            g_current = frame;
            g_state = ArmState::Capturing;
            g_active.store(true, std::memory_order_release);
            Log("profile capture started: frame 0 of %d", session->wantedFrames);
            return;
        }
        if (g_state != ArmState::Capturing || !g_session)
            return;

        session = g_session;
        std::shared_ptr<FrameCapture> finishing = g_current;
        g_current.reset();
        g_active.store(false, std::memory_order_release);
        uint32_t closedIndex = static_cast<uint32_t>(session->frames.size());
        if (finishing)
        {
            {
                std::lock_guard<std::mutex> flock(finishing->mutex);
                finishing->presentTime = aNow;
                finishing->presentIntervalMs = aIntervalMs;
            }
            closedIndex = finishing->index + 1;
        }
        if (closedIndex >= static_cast<uint32_t>(session->wantedFrames))
        {
            g_state = ArmState::Done;
            g_unhookRequested.store(true, std::memory_order_release);
            becameDone = true;
            {
                std::lock_guard<std::mutex> slock(session->mutex);
                session->done = true;
                scheduleWrite = MaybeMarkWriteLocked(*session);
            }
        }
        else
        {
            auto frame = std::make_shared<FrameCapture>();
            frame->index = closedIndex;
            frame->session = session;
            {
                std::lock_guard<std::mutex> slock(session->mutex);
                session->frames.push_back(frame);
            }
            g_current = frame;
            g_active.store(true, std::memory_order_release);
        }
    }

    if (becameDone && session)
    {
        // Watchdog: if a command buffer of the capture never completes, still write the
        // frames that resolved instead of leaving the capture armed forever. A dispatch
        // source timer (not dispatch_after) so ProfileShutdown can cancel it at unload.
        dispatch_source_t timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, g_queue);
        if (timer)
        {
            dispatch_source_set_timer(
                timer,
                dispatch_time(DISPATCH_TIME_NOW, static_cast<int64_t>(kResolveTimeoutSeconds * NSEC_PER_SEC)),
                DISPATCH_TIME_FOREVER, 100ull * NSEC_PER_MSEC);
            std::shared_ptr<CaptureSession> sessionRef = session;
            dispatch_source_set_event_handler(timer, ^{
              if (g_shuttingDown.load(std::memory_order_acquire))
                  return;
              bool write = false;
              {
                  std::lock_guard<std::mutex> slock(sessionRef->mutex);
                  if (!sessionRef->written)
                  {
                      sessionRef->written = true;
                      sessionRef->timedOut = true;
                      sessionRef->resolvedAtTimeout = sessionRef->resolvedFrames.load(std::memory_order_relaxed);
                      write = true;
                  }
              }
              if (write)
              {
                  // Frames still unresolved at the timeout will never be resolved: return
                  // their sample buffers to the pool before the profile is written.
                  AbandonUnresolvedFrames(sessionRef);
                  WriteProfile(sessionRef);
              }
            });
            {
                std::lock_guard<std::mutex> lock(g_stateMutex);
                g_watchdogTimers.push_back(timer);
            }
            dispatch_resume(timer);
        }
    }
    if (scheduleWrite && session)
    {
        std::shared_ptr<CaptureSession> sessionRef = session;
        dispatch_async(g_queue, ^{
          if (!g_shuttingDown.load(std::memory_order_acquire))
              WriteProfile(sessionRef);
        });
    }
}

bool ProfileIsArmed()
{
    return g_armed.load(std::memory_order_acquire);
}

bool ProfileIsActive()
{
    return g_active.load(std::memory_order_acquire);
}

bool ProfileTakeUnhookRequest()
{
    return g_unhookRequested.exchange(false, std::memory_order_acq_rel);
}

void ProfileShutdown()
{
    // Neutralise anything already queued on the resolve queue, then cancel the pending
    // watchdogs so no block from this image can run after unload.
    g_shuttingDown.store(true, std::memory_order_release);
    std::shared_ptr<CaptureSession> session;
    std::vector<dispatch_source_t> timers;
    {
        std::lock_guard<std::mutex> lock(g_stateMutex);
        g_active.store(false, std::memory_order_release);
        g_armed.store(false, std::memory_order_release);
        g_unhookRequested.store(false, std::memory_order_release);
        g_current.reset();
        session = g_session;
        g_session.reset();
        g_state = ArmState::Idle;
        timers.swap(g_watchdogTimers);
    }
    for (dispatch_source_t timer : timers)
    {
        dispatch_source_cancel(timer);
        dispatch_release(timer);
    }
    if (g_queue)
    {
        // Drain: waits for any in-flight profile write or watchdog handler; blocks that
        // have not started see g_shuttingDown and do nothing.
        dispatch_sync(g_queue, ^{
        });
    }
    AbandonUnresolvedFrames(session);
    ReleasePool();
    g_shuttingDown.store(false, std::memory_order_release);
}

} // namespace mwobs
