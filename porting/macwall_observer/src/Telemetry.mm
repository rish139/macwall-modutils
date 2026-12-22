// macwall_observer Telemetry.mm: the always-on light telemetry rings and the live.json
// writer.
//
// Hook path: a command buffer's completed handler writes its GPUStartTime/GPUEndTime
// into a fixed ring slot (one atomic publication); a present writes the frame's
// present time into a fixed frame ring. No allocation, no locks.
// Writer path (Control thread, once a second): scans both rings with a seqlock-style
// re-read, groups the GPU intervals by frame, computes the union of busy time per
// frame, and writes live.json atomically (tmp + rename) next to the dylib.
//
// The seqlock read / union-of-intervals idea follows
// cp2077-metalfx-denoiser MetalTrace.mm (MIT, Cyberpunk 2077 macOS Modding Community)
// and VXpro vxprof.m.

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <QuartzCore/QuartzCore.h>

#include "Perf.hpp"
#include "Json.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

namespace
{
using namespace mwobs;

constexpr size_t kCbRing = 2048;
constexpr size_t kFrameRing = 1024;
constexpr double kLiveWindowSeconds = 1.0;

// Seqlock slots: a writer first sets seq to 0 (being written), stores the fields,
// then publishes seq = id + 1 with release. A reader loads seq (acquire), the fields
// (relaxed), fences, and reloads seq; the read counts only when both seq loads are the
// same non-zero value, so a slot rewritten mid-read is dropped instead of returning a
// mix of two command buffers. Fields are atomics so concurrent access is defined.
struct CbSlot
{
    std::atomic<uint64_t> seq{0};      // 1-based publication (cb index + 1), 0 = in flux
    std::atomic<double> t0{0.0};       // GPUStartTime (host seconds)
    std::atomic<double> t1{0.0};       // GPUEndTime (host seconds)
    std::atomic<uint64_t> frame{0};
};

struct FrameSlot
{
    std::atomic<uint64_t> seq{0};          // frame number + 1, 0 = in flux
    std::atomic<double> presentTime{0.0};  // CACurrentMediaTime
};

CbSlot g_cbRing[kCbRing];
FrameSlot g_frameRing[kFrameRing];
std::atomic<uint64_t> g_cbSeq{0};
std::atomic<uint64_t> g_frameSeq{0};
std::atomic<double> g_lastPresent{0.0};

// Writer-thread state (only the Control thread touches these after start).
std::map<uint64_t, std::vector<std::pair<double, double>>> g_recentCb;
// Consumed-sequence window for command buffer completions. Completions can arrive out
// of commit order, so a single high-water mark would drop a late one forever. All seqs
// <= g_consumedBase are consumed; the next kConsumedWindow seqs are tracked in a small
// bitmap. A completion falling further behind than the window is already gone from the
// ring and is dropped.
constexpr uint64_t kConsumedWindow = 256;
constexpr size_t kConsumedWords = kConsumedWindow / 64;
uint64_t g_consumedBase = 0;
std::array<uint64_t, kConsumedWords> g_consumedBits{};

bool IsCbConsumed(uint64_t aSeq)
{
    if (aSeq <= g_consumedBase)
        return true;
    const uint64_t offset = aSeq - g_consumedBase - 1;
    if (offset >= kConsumedWindow)
        return false;
    return ((g_consumedBits[offset / 64] >> (offset % 64)) & 1ull) != 0;
}

// Drops the lowest aShift bits of the window and shifts the rest down.
void ShiftConsumedWindow(uint64_t aShift)
{
    if (aShift >= kConsumedWindow)
    {
        g_consumedBits.fill(0);
        return;
    }
    const uint64_t wordShift = aShift / 64;
    const uint64_t bitShift = aShift % 64;
    std::array<uint64_t, kConsumedWords> out{};
    for (size_t i = 0; i < kConsumedWords; ++i)
    {
        const size_t src = i + wordShift;
        if (src >= kConsumedWords)
            break;
        uint64_t value = g_consumedBits[src] >> bitShift;
        if (bitShift && src + 1 < kConsumedWords)
            value |= g_consumedBits[src + 1] << (64 - bitShift);
        out[i] = value;
    }
    g_consumedBits = out;
}

void MarkCbConsumed(uint64_t aSeq)
{
    if (aSeq <= g_consumedBase)
        return;
    if (aSeq - g_consumedBase > kConsumedWindow)
    {
        const uint64_t newBase = aSeq - kConsumedWindow;
        ShiftConsumedWindow(newBase - g_consumedBase);
        g_consumedBase = newBase;
    }
    const uint64_t offset = aSeq - g_consumedBase - 1;
    g_consumedBits[offset / 64] |= 1ull << (offset % 64);
    while ((g_consumedBits[0] & 1ull) != 0)
    {
        ++g_consumedBase;
        ShiftConsumedWindow(1);
    }
}
double g_lastWriteTime = 0.0;

std::mutex g_pathMutex;
std::string g_lastProfile;
bool g_liveWriteFailed = false;

double Percentile(std::vector<double> aValues, double aPercentile)
{
    if (aValues.empty())
        return 0.0;
    std::sort(aValues.begin(), aValues.end());
    const double pos = aPercentile * static_cast<double>(aValues.size() - 1);
    const size_t lo = static_cast<size_t>(std::floor(pos));
    const size_t hi = std::min(aValues.size() - 1, lo + 1);
    const double frac = pos - static_cast<double>(lo);
    return aValues[lo] * (1.0 - frac) + aValues[hi] * frac;
}

double UnionMs(const std::vector<std::pair<double, double>>& aIntervals)
{
    if (aIntervals.empty())
        return 0.0;
    std::vector<std::pair<double, double>> sorted;
    sorted.reserve(aIntervals.size());
    for (const auto& interval : aIntervals)
    {
        if (interval.second > interval.first)
            sorted.emplace_back(interval.first, interval.second);
    }
    if (sorted.empty())
        return 0.0;
    std::sort(sorted.begin(), sorted.end());
    double total = 0.0;
    double curStart = sorted[0].first;
    double curEnd = sorted[0].second;
    for (size_t i = 1; i < sorted.size(); ++i)
    {
        if (sorted[i].first > curEnd)
        {
            total += curEnd - curStart;
            curStart = sorted[i].first;
            curEnd = sorted[i].second;
        }
        else
        {
            curEnd = std::max(curEnd, sorted[i].second);
        }
    }
    total += curEnd - curStart;
    return total * 1000.0;
}

// Keeps the newest kHistoryKeep live-<pid>.jsonl session files (by mtime).
constexpr size_t kHistoryKeep = 10;

void PruneHistoryFiles()
{
    const std::string dir = PluginDir();
    DIR* handle = ::opendir(dir.c_str());
    if (!handle)
        return;
    std::vector<std::pair<long long, std::string>> files;
    while (dirent* entry = ::readdir(handle))
    {
        const std::string name = entry->d_name;
        if (name.size() > 11 && name.rfind("live-", 0) == 0 && name.substr(name.size() - 6) == ".jsonl")
        {
            struct stat st{};
            const std::string full = dir + "/" + name;
            if (::stat(full.c_str(), &st) == 0)
                files.emplace_back(static_cast<long long>(st.st_mtime), full);
        }
    }
    ::closedir(handle);
    if (files.size() <= kHistoryKeep)
        return;
    std::sort(files.begin(), files.end());
    for (size_t i = 0; i + kHistoryKeep < files.size(); ++i)
        ::unlink(files[i].second.c_str());
}

void AppendHistoryLine(const std::string& aLine)
{
    static int s_fd = -2;
    if (s_fd == -2)
    {
        PruneHistoryFiles();
        const std::string historyPath =
            PluginDir() + "/live-" + std::to_string(static_cast<long long>(getpid())) + ".jsonl";
        s_fd = ::open(historyPath.c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
        if (s_fd < 0)
            Warn("cannot open %s: %s", historyPath.c_str(), std::strerror(errno));
    }
    if (s_fd >= 0)
    {
        const ssize_t written = ::write(s_fd, aLine.data(), aLine.size());
        (void)written;
    }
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

} // namespace

namespace mwobs
{

uint64_t TelemetryCurrentFrame()
{
    return g_frameSeq.load(std::memory_order_acquire);
}

double TelemetryNotePresent(double aNow)
{
    // Close the frame that was being encoded since the previous present and open the
    // next one. Returns the previous present time (0 when there was none yet).
    // fetch_add, not load+store: presents can come from more than one thread
    // (the game's present thread and MetalFX's interpolation present queue), and
    // two presents racing must never share or overwrite a frame slot.
    const double previous = g_lastPresent.exchange(aNow, std::memory_order_acq_rel);
    const uint64_t frame = g_frameSeq.fetch_add(1, std::memory_order_acq_rel);
    FrameSlot& slot = g_frameRing[frame % kFrameRing];
    slot.seq.store(0, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    slot.presentTime.store(aNow, std::memory_order_relaxed);
    slot.seq.store(frame + 1, std::memory_order_release);
    return previous;
}

void TelemetryNoteCommit(void* aCb, uint64_t aFrame)
{
    const uint64_t index = g_cbSeq.fetch_add(1, std::memory_order_acq_rel);
    CbSlot* slot = &g_cbRing[index % kCbRing];
    id cb = (id)aCb;
    [(id<MTLCommandBuffer>)cb addCompletedHandler:^(id<MTLCommandBuffer> c) {
      const double start = c.GPUStartTime;
      const double end = c.GPUEndTime;
      if (end > start && start > 0.0)
      {
          // If a much later commit already reused and published this ring slot, do not
          // overwrite it with this stale completion.
          if (slot->seq.load(std::memory_order_relaxed) > index + 1)
              return;
          slot->seq.store(0, std::memory_order_relaxed);
          std::atomic_thread_fence(std::memory_order_release);
          slot->t0.store(start, std::memory_order_relaxed);
          slot->t1.store(end, std::memory_order_relaxed);
          slot->frame.store(aFrame, std::memory_order_relaxed);
          slot->seq.store(index + 1, std::memory_order_release);
      }
    }];
}

void TelemetrySetLastProfile(const std::string& aPath)
{
    std::lock_guard<std::mutex> lock(g_pathMutex);
    g_lastProfile = aPath;
}

void TelemetryWriteLive()
{
    if (!GetConfig().telemetry)
        return;

    const double now = CACurrentMediaTime();
    const double windowStart = g_lastWriteTime > 0.0 ? g_lastWriteTime : now - kLiveWindowSeconds;
    g_lastWriteTime = now;
    const double windowSeconds = now - windowStart > 0.001 ? now - windowStart : 0.001;

    // --- presents in the last window ------------------------------------------------
    struct Present
    {
        uint64_t frame;
        double time;
    };
    std::vector<Present> presents;
    presents.reserve(256);
    for (size_t i = 0; i < kFrameRing; ++i)
    {
        FrameSlot& slot = g_frameRing[i];
        const uint64_t s1 = slot.seq.load(std::memory_order_acquire);
        if (s1 == 0)
            continue;
        const double time = slot.presentTime.load(std::memory_order_relaxed);
        std::atomic_thread_fence(std::memory_order_acquire);
        const uint64_t s2 = slot.seq.load(std::memory_order_relaxed);
        if (s1 != s2)
            continue;
        if (time > windowStart - 10.0 && time <= now + 0.05)
            presents.push_back({s1 - 1, time});
    }
    std::sort(presents.begin(), presents.end(),
              [](const Present& a, const Present& b) { return a.frame < b.frame; });

    std::vector<double> presentIntervalsMs;
    std::vector<uint64_t> framesInWindow;
    double previousTime = 0.0;
    for (const Present& p : presents)
    {
        if (p.time <= windowStart)
        {
            previousTime = p.time;
            continue;
        }
        if (previousTime > 0.0)
            presentIntervalsMs.push_back((p.time - previousTime) * 1000.0);
        previousTime = p.time;
        framesInWindow.push_back(p.frame);
    }
    const double fps = static_cast<double>(framesInWindow.size()) / windowSeconds;

    // --- new command buffer intervals since the last tick ---------------------------
    struct CbEntry
    {
        uint64_t seq;
        uint64_t frame;
        double t0;
        double t1;
    };
    std::vector<CbEntry> fresh;
    fresh.reserve(512);
    for (size_t i = 0; i < kCbRing; ++i)
    {
        CbSlot& slot = g_cbRing[i];
        const uint64_t s1 = slot.seq.load(std::memory_order_acquire);
        if (s1 == 0 || IsCbConsumed(s1))
            continue;
        const uint64_t frame = slot.frame.load(std::memory_order_relaxed);
        const double t0 = slot.t0.load(std::memory_order_relaxed);
        const double t1 = slot.t1.load(std::memory_order_relaxed);
        std::atomic_thread_fence(std::memory_order_acquire);
        const uint64_t s2 = slot.seq.load(std::memory_order_relaxed);
        if (s1 != s2)
            continue;
        fresh.push_back({s1, frame, t0, t1});
    }
    std::sort(fresh.begin(), fresh.end(), [](const CbEntry& a, const CbEntry& b) { return a.seq < b.seq; });
    for (const CbEntry& entry : fresh)
    {
        if (IsCbConsumed(entry.seq))
            continue;
        g_recentCb[entry.frame].emplace_back(entry.t0, entry.t1);
        MarkCbConsumed(entry.seq);
    }

    const uint64_t currentFrame = g_frameSeq.load(std::memory_order_relaxed);
    const uint64_t pruneBefore = currentFrame > 240 ? currentFrame - 240 : 0;
    for (auto it = g_recentCb.begin(); it != g_recentCb.end();)
    {
        if (it->first < pruneBefore)
            it = g_recentCb.erase(it);
        else
            ++it;
    }

    // --- per-frame GPU busy over the presented frames --------------------------------
    std::vector<double> gpuBusyMs;
    gpuBusyMs.reserve(framesInWindow.size());
    double totalCbs = 0.0;
    for (uint64_t frame : framesInWindow)
    {
        auto it = g_recentCb.find(frame);
        if (it == g_recentCb.end())
        {
            gpuBusyMs.push_back(0.0);
            continue;
        }
        gpuBusyMs.push_back(UnionMs(it->second));
        totalCbs += static_cast<double>(it->second.size());
    }
    const double cbPerFrame = framesInWindow.empty() ? 0.0 : totalCbs / static_cast<double>(framesInWindow.size());

    std::string lastProfileJson = "null";
    {
        std::lock_guard<std::mutex> lock(g_pathMutex);
        if (!g_lastProfile.empty())
        {
            lastProfileJson.clear();
            JsonAppendQuoted(lastProfileJson, g_lastProfile);
        }
    }

    std::string body;
    body.reserve(512);
    body += '{';
    JsonAppendStringField(body, "schema", "macwall.observer.live.v1");
    JsonAppendIntField(body, "pid", static_cast<long long>(getpid()));
    JsonAppendDoubleField(body, "t", [[NSDate date] timeIntervalSince1970], 3);
    JsonAppendDoubleField(body, "fps_presented", fps, 2);
    JsonAppendIntField(body, "presents", static_cast<long long>(framesInWindow.size()));
    JsonAppendDoubleField(body, "frame_ms_p05", Percentile(presentIntervalsMs, 0.05), 3);
    JsonAppendDoubleField(body, "frame_ms_p50", Percentile(presentIntervalsMs, 0.5), 3);
    JsonAppendDoubleField(body, "frame_ms_p95", Percentile(presentIntervalsMs, 0.95), 3);
    JsonAppendDoubleField(body, "frame_ms_max",
                          presentIntervalsMs.empty()
                              ? 0.0
                              : *std::max_element(presentIntervalsMs.begin(), presentIntervalsMs.end()),
                          3);
    JsonAppendDoubleField(body, "gpu_busy_ms_p50", Percentile(gpuBusyMs, 0.5), 3);
    JsonAppendDoubleField(body, "gpu_busy_ms_p95", Percentile(gpuBusyMs, 0.95), 3);
    JsonAppendDoubleField(body, "cb_per_frame", cbPerFrame, 2);
    {
        uint64_t patched = 0, substituted = 0, fallback = 0;
        MotionFixCounters(patched, substituted, fallback);
        body += "\"fg_motion_from_scaler\":";
        body += GetConfig().fgMotionFromScaler ? "true," : "false,";
        JsonAppendIntField(body, "fg_motion_interpolators", static_cast<long long>(patched));
        JsonAppendIntField(body, "fg_motion_substituted", static_cast<long long>(substituted));
        JsonAppendIntField(body, "fg_motion_fallback", static_cast<long long>(fallback));
    }

    body += "\"profiling\":";
    body += ProfileIsArmed() ? "true" : "false";
    body += ",\"last_profile\":";
    body += lastProfileJson;
    body += "}\n";

    const std::string path = PluginDir() + "/live.json";
    // Append the same line to a per-session history (live-<pid>.jsonl) so a whole
    // run can be read back afterwards; live.json keeps only the latest second.
    AppendHistoryLine(body);
    if (!WriteFileAtomic(path, body))
    {
        if (!g_liveWriteFailed)
        {
            g_liveWriteFailed = true;
            Warn("cannot write %s: %s", path.c_str(), std::strerror(errno));
        }
    }
    else
    {
        g_liveWriteFailed = false;
    }
}

} // namespace mwobs
