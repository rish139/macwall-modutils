#pragma once

// Shared between Hooks.mm (records encoders while a capture runs) and Profile.mm
// (owns the capture session, resolves counter samples and writes the profile).
// Plain C++ only: ObjC types stay inside the .mm files.

#include <atomic>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

namespace mwobs
{

// Bounds on one captured frame: the game is around 200 encoders/frame, the cap keeps
// a pathological frame from growing without bound.
constexpr uint32_t kMaxEncodersPerFrame = 1024;

struct AttachmentInfo
{
    std::string slot;        // "color0".."color7", "depth", "stencil"
    std::string pixelFormat; // MTLPixelFormat name, or "id<N>" when unknown
    int pixelFormatId = 0;
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t sampleCount = 0;
    std::string loadAction;
    std::string storeAction;
    uint64_t textureHash = 0; // FNV-1a 64 of the texture pointer (identity inside a frame)
};

// First kMaxDispatchDims dispatches of a compute encoder (capture only).
constexpr uint32_t kMaxDispatchDims = 32;
constexpr uint8_t kDispatchGroups = 0;   // dispatchThreadgroups: groups = threadgroup count
constexpr uint8_t kDispatchThreads = 1;  // dispatchThreads: groups = total threads (non-uniform)
constexpr uint8_t kDispatchIndirect = 2; // size in a GPU buffer: groups unknown (0)
struct DispatchDims
{
    uint8_t kind = 0;
    uint32_t groups[3] = {0, 0, 0};
    uint32_t threads[3] = {0, 0, 0};
};

struct EncoderInfo
{
    uint32_t index = 0; // encoder index inside the frame (creation order)
    uint32_t cbIndex = 0;
    std::string type; // render / compute / blit / accel / resource-state / other
    std::string label;
    std::string cbLabel;
    std::string pipelines[3]; // first 3 distinct pipeline-state labels
    std::atomic<uint32_t> pipelineSets{0};
    std::atomic<uint32_t> pipelineCount{0};
    std::atomic<uint32_t> draws{0};
    std::atomic<uint32_t> dispatches{0};
    std::vector<AttachmentInfo> attachments; // render passes only
    DispatchDims dispatchDims[kMaxDispatchDims];
    std::atomic<uint32_t> dispatchDimCount{0};
    uint32_t sampleBuffer = 0;               // index into FrameCapture::sampleBuffers
    uint32_t sampleBase = 0;
    uint32_t sampleCount = 0; // 0 none, 2 encoder start/end, 4 render vertex+fragment
    uint64_t samples[4] = {0, 0, 0, 0};
    bool timingValid = false;   // filled on resolve
    bool timingInvalid = false; // had samples, failed the command-buffer window check
    double gpuStartMs = 0.0;    // relative to the frame's earliest GPU timestamp
    double gpuEndMs = 0.0;
    double gpuMs = 0.0;
};

struct CbInfo
{
    uint32_t index = 0;
    std::string label;
    std::atomic<bool> completed{false};
    std::atomic<bool> timed{false};
    double gpuStart = 0.0; // host seconds (GPUStartTime)
    double gpuEnd = 0.0;
};

struct SampleBufferUse
{
    void* sampleBuffer = nullptr; // id<MTLCounterSampleBuffer>, owned by the pool / frame
    uint32_t used = 0;
};

struct CaptureSession;

struct FrameCapture
{
    uint32_t index = 0;
    std::mutex mutex; // guards encoders, cbs, sampleBuffers and encoder labels
    std::vector<std::unique_ptr<EncoderInfo>> encoders;
    std::vector<std::unique_ptr<CbInfo>> cbs;
    std::vector<SampleBufferUse> sampleBuffers;
    std::atomic<uint32_t> pendingCbs{0};
    double presentTime = 0.0;
    double presentIntervalMs = -1.0; // negative = unknown (null in JSON)
    std::atomic<bool> resolved{false};
    bool truncatedEncoders = false;
    bool truncatedPipelines = false;
    std::weak_ptr<CaptureSession> session;
};

// --- called from Metal hooks (Hooks.mm) -----------------------------------------
std::shared_ptr<FrameCapture> ProfileCurrentFrame();
bool ProfileCounterSamplingEnabled();
struct SampleAlloc
{
    bool ok = false;
    void* sampleBuffer = nullptr;
    uint32_t bufferIndex = 0;
    uint32_t base = 0;
};
SampleAlloc ProfileAllocSamples(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCount);
uint32_t ProfileAddCb(const std::shared_ptr<FrameCapture>& aFrame, const char* aLabel);
uint32_t ProfileAddEncoder(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCbIndex, const char* aType,
                           const char* aLabel, const std::vector<AttachmentInfo>& aAttachments, bool aSampling,
                           uint32_t aBufferIndex, uint32_t aSampleBase, uint32_t aSampleCount,
                           EncoderInfo** aOutInfo = nullptr);
void ProfileCbCompleted(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCbIndex, double aGpuStart,
                        double aGpuEnd);

} // namespace mwobs
