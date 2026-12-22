// macwall_observer Hooks.mm: discovery of the game's private Metal driver classes and the
// swizzles that measure a raster frame without changing it.
//
// Portions of the swizzling scheme, the throwaway-encoder class discovery, the
// render-pass sample-buffer attachment handling and the pixel-format table are
// ported from cp2077-metalfx-denoiser MetalTrace.mm (MIT, Cyberpunk 2077 macOS Modding Community)
// and from VXpro's shims/vxprof.m (same sample-buffer attachment
// and descriptor-swap pattern for compute/blit/accel passes). Ideas and code used
// with care; this file only measures, it never edits a pass's load/store actions,
// attachments or pipeline state.
//
// Two hook layers:
//   cheap path (always installed, telemetry/config): commit + present only. Every
//     command buffer gets one completed handler that writes GPUStartTime/GPUEndTime
//     into a fixed slot; presents mark frame boundaries.
//   profiling hooks (installed while a capture is armed, restored when it ends):
//     encoder creation on the command-buffer class, pipeline-state setters and the
//     draw/dispatch counters on the encoder classes. They pass straight through
//     whenever no capture frame is open (a single relaxed atomic load).

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <MetalFX/MetalFX.h>
#import <QuartzCore/QuartzCore.h>

#include <objc/runtime.h>

#include "Perf.hpp"
#include "Capture.hpp"

#include <algorithm>
#include <functional>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

@interface MPEncRef : NSObject
{
  @public
    // `frame` keeps the capture (and so `info`, which the frame owns through a
    // unique_ptr) alive for as long as the encoder carries this association.
    // Hot paths (draw/dispatch/pipeline notes) use `info` directly and never index
    // frame->encoders: other threads append to that vector while this one encodes,
    // and a reallocation moves its unique_ptrs.
    std::shared_ptr<mwobs::FrameCapture> frame;
    mwobs::EncoderInfo* info;
    uint32_t index;
}
@end

@implementation MPEncRef
@end

@interface MPCbRef : NSObject
{
  @public
    std::shared_ptr<mwobs::FrameCapture> frame;
    uint32_t index;
    std::atomic<bool> handlerAdded;
}
@end

@implementation MPCbRef
@end

namespace
{
using namespace mwobs;

// ---------------------------------------------------------------------------------
// Internal guard: the plugin's own Metal work (class discovery, sample buffers) runs
// inside it, and every hook passes straight through while it is set.
// ---------------------------------------------------------------------------------
thread_local int t_internal = 0;

struct InternalGuard
{
    InternalGuard()
    {
        ++t_internal;
    }
    ~InternalGuard()
    {
        --t_internal;
    }
    InternalGuard(const InternalGuard&) = delete;
    InternalGuard& operator=(const InternalGuard&) = delete;
};

// ---------------------------------------------------------------------------------
// Swizzling table: one Orig per selector, holding the saved original IMP per hooked
// class (the same selector is hooked on several classes, e.g. every encoder class).
// ---------------------------------------------------------------------------------
struct Orig
{
    std::atomic<int> n{0};
    Class cls[8]{};
    IMP imp[8]{};
};

IMP FindImp(Orig& aOrig, id aSelf)
{
    const int n = aOrig.n.load(std::memory_order_acquire);
    for (Class c = object_getClass(aSelf); c; c = class_getSuperclass(c))
    {
        for (int i = 0; i < n; ++i)
        {
            if (aOrig.cls[i] == c && aOrig.imp[i])
                return aOrig.imp[i];
        }
    }
    return n > 0 ? aOrig.imp[0] : nullptr;
}

#define ORIG(aOrig, aFn, aSelf) reinterpret_cast<aFn>(FindImp(aOrig, aSelf))

struct InstalledHook
{
    Class cls;
    SEL sel;
    IMP original;
};

std::mutex g_hookMutex;
std::mutex g_lifecycleMutex;
std::mutex g_missingMutex;
std::vector<InstalledHook> g_cheapInstalled;
std::vector<InstalledHook> g_profInstalled;
std::vector<std::string> g_missingLogged;

// Restores every recorded hook by looking the method up again at restore time.
void RestoreListLocked(std::vector<InstalledHook>& aList)
{
    for (auto it = aList.rbegin(); it != aList.rend(); ++it)
    {
        Method m = class_getInstanceMethod(it->cls, it->sel);
        if (m)
            method_setImplementation(m, it->original);
    }
    aList.clear();
}

void LogMissingOnce(const char* aStage, Class aClass, SEL aSel)
{
    const std::string key =
        std::string(aStage) + ":" + (aClass ? class_getName(aClass) : "?") + ":" + sel_getName(aSel);
    {
        std::lock_guard<std::mutex> lock(g_missingMutex);
        if (std::find(g_missingLogged.begin(), g_missingLogged.end(), key) != g_missingLogged.end())
            return;
        g_missingLogged.push_back(key);
    }
    Warn("hook skipped: -[%s %s] not found (%s)", aClass ? class_getName(aClass) : "?", sel_getName(aSel), aStage);
}

// Swaps aRepl in for aClass' aSel and remembers the original IMP for RestoreHooks.
// Never double-hooks: an IMP that is already the replacement is left alone, and an
// IMP that belongs to someone else is skipped with a warning instead of chaining.
bool Hook(Class aClass, SEL aSel, IMP aRepl, Orig& aOrig, bool aPermanent)
{
    if (!aClass)
    {
        LogMissingOnce(aPermanent ? "cheap" : "profile", aClass, aSel);
        return false;
    }

    std::lock_guard<std::mutex> lock(g_hookMutex);
    Method m = class_getInstanceMethod(aClass, aSel);
    if (!m)
    {
        LogMissingOnce(aPermanent ? "cheap" : "profile", aClass, aSel);
        return false;
    }

    IMP cur = method_getImplementation(m);
    if (cur == aRepl)
        return true; // inherited from a class already hooked: that one answers

    const int n = aOrig.n.load(std::memory_order_relaxed);
    for (int i = 0; i < n; ++i)
    {
        if (aOrig.cls[i] == aClass)
        {
            // Re-arming after a restore: only re-swap while the method still carries
            // the original IMP this table saved.
            if (cur != aOrig.imp[i])
            {
                Warn("hook skipped: -[%s %s] was re-implemented by another component (never chained)",
                     class_getName(aClass), sel_getName(aSel));
                return false;
            }
            (aPermanent ? g_cheapInstalled : g_profInstalled).push_back({aClass, aSel, aOrig.imp[i]});
            method_setImplementation(m, aRepl);
            return true;
        }
    }

    if (n >= 8)
    {
        Warn("hook skipped: -[%s %s] already has %d hooked classes", class_getName(aClass), sel_getName(aSel), n);
        return false;
    }

    // Add the method to the concrete class when it is inherited, so a superclass
    // shared with other classes (and other hooks) is never modified.
    if (class_addMethod(aClass, aSel, cur, method_getTypeEncoding(m)))
        m = class_getInstanceMethod(aClass, aSel);

    aOrig.cls[n] = aClass;
    aOrig.imp[n] = cur;
    aOrig.n.store(n + 1, std::memory_order_release);
    (aPermanent ? g_cheapInstalled : g_profInstalled).push_back({aClass, aSel, cur});
    method_setImplementation(m, aRepl);
    return true;
}

// ---------------------------------------------------------------------------------
// Objective-C references attached to game objects during a capture. Each holds the
// capture frame it belongs to, so a record stays valid until its frame is written.
// ---------------------------------------------------------------------------------
char kEncKey;
char kPsoNameKey; // pipeline -> shader function names (see "Pipeline naming")
char kCbKey;

// ---------------------------------------------------------------------------------
// Driver classes and the game's Metal device.
// ---------------------------------------------------------------------------------
id<MTLDevice> g_device = nil;
id<MTLCounterSet> g_timestampSet = nil;

struct DriverClasses
{
    Class commandBuffer = nil;
    Class compute = nil;
    Class computeConcurrent = nil;
    Class render = nil;
    Class renderFromParallel = nil;
    Class parallel = nil;
    Class blit = nil;
    Class accel = nil;
    Class resourceState = nil;
};

DriverClasses g_classes;
bool g_cheapHooksInstalled = false;
bool g_profHooksInstalled = false;

// Makes one throwaway queue, command buffer and encoder of every kind on the game's
// device and remembers their concrete (private AGX*) classes. Nothing is committed.
bool DiscoverClasses()
{
    @autoreleasepool
    {
        InternalGuard guard;
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        if (!dev)
        {
            Warn("no Metal device (MTLCreateSystemDefaultDevice returned nil)");
            return false;
        }
        if (g_device == nil)
            g_device = [dev retain];
        g_classes = DriverClasses{};

        id<MTLCommandQueue> queue = [dev newCommandQueue];
        if (!queue)
        {
            Warn("newCommandQueue returned nil; cannot discover driver classes");
            return false;
        }

        id<MTLCommandBuffer> cb = [queue commandBuffer];
        if (!cb)
        {
            Warn("commandBuffer returned nil; cannot discover driver classes");
            [queue release];
            return false;
        }
        g_classes.commandBuffer = object_getClass(cb);

        id<MTLComputeCommandEncoder> ce = [cb computeCommandEncoder];
        if (ce)
        {
            g_classes.compute = object_getClass(ce);
            [ce endEncoding];
        }
        ce = [cb computeCommandEncoderWithDispatchType:MTLDispatchTypeConcurrent];
        if (ce)
        {
            g_classes.computeConcurrent = object_getClass(ce);
            [ce endEncoding];
        }

        MTLTextureDescriptor* td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA8Unorm
                                                                                     width:4
                                                                                    height:4
                                                                                 mipmapped:NO];
        td.usage = MTLTextureUsageRenderTarget;
        id<MTLTexture> rt = [dev newTextureWithDescriptor:td];
        if (rt)
        {
            MTLRenderPassDescriptor* rp = [MTLRenderPassDescriptor renderPassDescriptor];
            rp.colorAttachments[0].texture = rt;
            rp.colorAttachments[0].loadAction = MTLLoadActionDontCare;
            rp.colorAttachments[0].storeAction = MTLStoreActionDontCare;
            id<MTLRenderCommandEncoder> re = [cb renderCommandEncoderWithDescriptor:rp];
            if (re)
            {
                g_classes.render = object_getClass(re);
                [re endEncoding];
            }
            id<MTLParallelRenderCommandEncoder> pr = [cb parallelRenderCommandEncoderWithDescriptor:rp];
            if (pr)
            {
                g_classes.parallel = object_getClass(pr);
                id<MTLRenderCommandEncoder> sub = [pr renderCommandEncoder];
                if (sub)
                {
                    g_classes.renderFromParallel = object_getClass(sub);
                    [sub endEncoding];
                }
                [pr endEncoding];
            }
            [rt release];
        }

        id<MTLBlitCommandEncoder> be = [cb blitCommandEncoder];
        if (be)
        {
            g_classes.blit = object_getClass(be);
            [be endEncoding];
        }

        if (dev.supportsRaytracing)
        {
            id<MTLAccelerationStructureCommandEncoder> ae = [cb accelerationStructureCommandEncoder];
            if (ae)
            {
                g_classes.accel = object_getClass(ae);
                [ae endEncoding];
            }
        }

        id<MTLResourceStateCommandEncoder> re = [cb resourceStateCommandEncoder];
        if (re)
        {
            g_classes.resourceState = object_getClass(re);
            [re endEncoding];
        }

        [queue release];
    }

    Log("classes: command buffer=%s compute=%s/%s render=%s/%s parallel=%s blit=%s accel=%s resource-state=%s",
        g_classes.commandBuffer ? class_getName(g_classes.commandBuffer) : "nil",
        g_classes.compute ? class_getName(g_classes.compute) : "nil",
        g_classes.computeConcurrent ? class_getName(g_classes.computeConcurrent) : "nil",
        g_classes.render ? class_getName(g_classes.render) : "nil",
        g_classes.renderFromParallel ? class_getName(g_classes.renderFromParallel) : "nil",
        g_classes.parallel ? class_getName(g_classes.parallel) : "nil",
        g_classes.blit ? class_getName(g_classes.blit) : "nil",
        g_classes.accel ? class_getName(g_classes.accel) : "nil",
        g_classes.resourceState ? class_getName(g_classes.resourceState) : "nil");
    return g_classes.commandBuffer != nil;
}

// ---------------------------------------------------------------------------------
// Present and commit: the cheap always-on path, plus the commit-time profiling
// completion handler while a capture is armed.
// ---------------------------------------------------------------------------------
void ProfileOnCommit(id aCb)
{
    // Associations only exist on command buffers that had encoders during a capture;
    // the last captured frame's CB commits after its present, which can be after the
    // profiling hooks were unhooked, so this checks the association rather than the
    // armed flag.
    MPCbRef* ref = (MPCbRef*)objc_getAssociatedObject(aCb, &kCbKey);
    if (!ref)
        return;
    if (ref->handlerAdded.exchange(true, std::memory_order_acq_rel))
        return;

    std::shared_ptr<mwobs::FrameCapture> frame = ref->frame;
    const uint32_t index = ref->index;
    [(id<MTLCommandBuffer>)aCb addCompletedHandler:^(id<MTLCommandBuffer> c) {
      const double start = c.GPUStartTime;
      const double end = c.GPUEndTime;
      mwobs::ProfileCbCompleted(frame, index, start, end);
    }];
}

// Present work is needed while telemetry is on, and while a capture is armed/active
// (ProfileOnPresent records frame boundaries). With telemetry off and nothing armed,
// present hooks do no ring writes and no drawable association.
std::atomic<double> g_presentClock{0.0};

bool PresentCountingNeeded()
{
    return GetConfig().telemetry || ProfileIsArmed() || ProfileIsActive();
}

void HandlePresent()
{
    try
    {
        if (!PresentCountingNeeded())
            return;
        const double now = CACurrentMediaTime();
        const double previous = GetConfig().telemetry ? TelemetryNotePresent(now)
                                                      : g_presentClock.exchange(now, std::memory_order_acq_rel);
        const double intervalMs = previous > 0.0 ? (now - previous) * 1000.0 : -1.0;
        ProfileOnPresent(now, intervalMs);
    }
    catch (...)
    {
    }
}

// One present per drawable. -[MTLCommandBuffer presentDrawable:] may present
// through the drawable's own -present later (from a scheduled handler), so a
// drawable handed to a command buffer is marked and its drawable-level present
// is not counted again. A drawable presented directly (no command buffer) is
// counted at the drawable hook.
char kPresentCountedKey;

void CountCbPresent(id aDrawable)
{
    if (!PresentCountingNeeded())
        return;
    HandlePresent();
    if (aDrawable)
    {
        objc_setAssociatedObject(aDrawable, &kPresentCountedKey, @YES,
                                 OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
}

void CountDrawablePresent(id aDrawable)
{
    if (!PresentCountingNeeded())
        return;
    if (aDrawable && objc_getAssociatedObject(aDrawable, &kPresentCountedKey))
        return;
    HandlePresent();
}

using ImpVoid = void (*)(id, SEL);
using ImpId = id (*)(id, SEL);
using ImpId1 = id (*)(id, SEL, id);
using ImpPresent = void (*)(id, SEL, id);
using ImpPresentTime = void (*)(id, SEL, id, CFTimeInterval);
using ImpTime = void (*)(id, SEL, CFTimeInterval);

Orig o_cbCommit;
Orig o_cbPresent;
Orig o_cbPresentAt;
Orig o_cbPresentAfter;
Orig o_drPresent;
Orig o_drPresentAt;
Orig o_drPresentAfter;

void H_cbCommit(id self, SEL sel)
{
    if (!t_internal)
    {
        try
        {
            if (GetConfig().telemetry)
                TelemetryNoteCommit(self, TelemetryCurrentFrame());
            ProfileOnCommit(self);
        }
        catch (...)
        {
        }
    }
    ORIG(o_cbCommit, ImpVoid, self)(self, sel);
}

void H_cbPresent(id self, SEL sel, id drawable)
{
    if (!t_internal)
        CountCbPresent(drawable);
    ORIG(o_cbPresent, ImpPresent, self)(self, sel, drawable);
}

void H_cbPresentAt(id self, SEL sel, id drawable, CFTimeInterval atTime)
{
    if (!t_internal)
        CountCbPresent(drawable);
    ORIG(o_cbPresentAt, ImpPresentTime, self)(self, sel, drawable, atTime);
}

void H_cbPresentAfter(id self, SEL sel, id drawable, CFTimeInterval duration)
{
    if (!t_internal)
        CountCbPresent(drawable);
    ORIG(o_cbPresentAfter, ImpPresentTime, self)(self, sel, drawable, duration);
}

void H_drPresent(id self, SEL sel)
{
    if (!t_internal)
        CountDrawablePresent(self);
    ORIG(o_drPresent, ImpVoid, self)(self, sel);
}

void H_drPresentAt(id self, SEL sel, CFTimeInterval atTime)
{
    if (!t_internal)
        CountDrawablePresent(self);
    ORIG(o_drPresentAt, ImpTime, self)(self, sel, atTime);
}

void H_drPresentAfter(id self, SEL sel, CFTimeInterval duration)
{
    if (!t_internal)
        CountDrawablePresent(self);
    ORIG(o_drPresentAfter, ImpTime, self)(self, sel, duration);
}

// ---------------------------------------------------------------------------------
// Capture bookkeeping helpers (only active while a capture frame is open).
// ---------------------------------------------------------------------------------
const std::vector<AttachmentInfo> kNoAttachments;

const char* PixelFormatName(NSInteger aFormat)
{
    switch (aFormat)
    {
    case 10:
        return "R8Unorm";
    case 13:
        return "R8Uint";
    case 20:
        return "R16Unorm";
    case 23:
        return "R16Uint";
    case 25:
        return "R16Float";
    case 30:
        return "RG8Unorm";
    case 53:
        return "R32Uint";
    case 55:
        return "R32Float";
    case 60:
        return "RG16Unorm";
    case 62:
        return "RG16Snorm";
    case 63:
        return "RG16Uint";
    case 65:
        return "RG16Float";
    case 70:
        return "RGBA8Unorm";
    case 71:
        return "RGBA8Unorm_sRGB";
    case 73:
        return "RGBA8Uint";
    case 80:
        return "BGRA8Unorm";
    case 81:
        return "BGRA8Unorm_sRGB";
    case 90:
        return "RGB10A2Unorm";
    case 92:
        return "RG11B10Float";
    case 93:
        return "RGB9E5Float";
    case 94:
        return "BGR10A2Unorm";
    case 103:
        return "RG32Uint";
    case 105:
        return "RG32Float";
    case 110:
        return "RGBA16Unorm";
    case 113:
        return "RGBA16Uint";
    case 115:
        return "RGBA16Float";
    case 123:
        return "RGBA32Uint";
    case 125:
        return "RGBA32Float";
    case 250:
        return "Depth16Unorm";
    case 252:
        return "Depth32Float";
    case 253:
        return "Stencil8";
    case 260:
        return "Depth32Float_Stencil8";
    case 261:
        return "X32_Stencil8";
    default:
        return nullptr;
    }
}

const char* LoadActionName(MTLLoadAction aAction)
{
    switch (aAction)
    {
    case MTLLoadActionLoad:
        return "load";
    case MTLLoadActionClear:
        return "clear";
    case MTLLoadActionDontCare:
        return "dont_care";
    default:
        return "unknown";
    }
}

const char* StoreActionName(MTLStoreAction aAction)
{
    switch (aAction)
    {
    case MTLStoreActionDontCare:
        return "dont_care";
    case MTLStoreActionStore:
        return "store";
    case MTLStoreActionMultisampleResolve:
        return "multisample_resolve";
    case MTLStoreActionStoreAndMultisampleResolve:
        return "store_and_multisample_resolve";
    case MTLStoreActionUnknown:
        return "unknown";
    default:
        return "other";
    }
}

uint64_t HashPointer(const void* aPtr)
{
    uint64_t hash = 14695981039346656037ULL;
    const uint64_t value = static_cast<uint64_t>(reinterpret_cast<uintptr_t>(aPtr));
    for (int i = 0; i < 8; ++i)
    {
        hash ^= (value >> (i * 8)) & 0xffu;
        hash *= 1099511628211ULL;
    }
    return hash;
}

AttachmentInfo MakeAttachment(const char* aSlot, id<MTLTexture> aTexture, MTLLoadAction aLoad, MTLStoreAction aStore,
                              NSUInteger aLevel)
{
    AttachmentInfo info;
    info.slot = aSlot;
    const MTLPixelFormat format = aTexture.pixelFormat;
    const char* name = PixelFormatName(format);
    if (name)
    {
        info.pixelFormat = name;
    }
    else
    {
        char buf[24];
        std::snprintf(buf, sizeof(buf), "id%ld", static_cast<long>(format));
        info.pixelFormat = buf;
    }
    info.pixelFormatId = static_cast<int>(format);
    const NSUInteger shift = aLevel < 24 ? aLevel : 24;
    info.width = static_cast<uint32_t>(aTexture.width >> shift);
    info.height = static_cast<uint32_t>(aTexture.height >> shift);
    info.sampleCount = static_cast<uint32_t>(aTexture.sampleCount);
    info.loadAction = LoadActionName(aLoad);
    info.storeAction = StoreActionName(aStore);
    info.textureHash = HashPointer((const void*)aTexture);
    return info;
}

void CollectAttachments(MTLRenderPassDescriptor* aDesc, std::vector<AttachmentInfo>& aOut)
{
    if (!aDesc)
        return;
    for (NSUInteger i = 0; i < 8; ++i)
    {
        MTLRenderPassColorAttachmentDescriptor* c = aDesc.colorAttachments[i];
        id<MTLTexture> t = c.texture;
        if (!t)
            continue;
        char slot[16];
        std::snprintf(slot, sizeof(slot), "color%lu", static_cast<unsigned long>(i));
        aOut.push_back(MakeAttachment(slot, t, c.loadAction, c.storeAction, c.level));
    }
    id<MTLTexture> d = aDesc.depthAttachment.texture;
    if (d)
        aOut.push_back(
            MakeAttachment("depth", d, aDesc.depthAttachment.loadAction, aDesc.depthAttachment.storeAction,
                           aDesc.depthAttachment.level));
    id<MTLTexture> s = aDesc.stencilAttachment.texture;
    if (s)
        aOut.push_back(MakeAttachment("stencil", s, aDesc.stencilAttachment.loadAction,
                                      aDesc.stencilAttachment.storeAction, aDesc.stencilAttachment.level));
}

const char* EncoderLabel(id aEnc)
{
    if (!aEnc)
        return "";
    NSString* label = [(id<MTLCommandEncoder>)aEnc label];
    return label ? label.UTF8String : "";
}

int32_t EnsureCbRef(id aCb, const std::shared_ptr<FrameCapture>& aFrame)
{
    MPCbRef* ref = (MPCbRef*)objc_getAssociatedObject(aCb, &kCbKey);
    if (ref)
    {
        if (ref->frame.get() == aFrame.get())
            return static_cast<int32_t>(ref->index);
        return -1;
    }
    NSString* label = [(id<MTLCommandBuffer>)aCb label];
    const uint32_t cbIndex = ProfileAddCb(aFrame, label ? label.UTF8String : "");
    if (cbIndex == UINT32_MAX)
        return -1; // frame already resolved (or gone): record nothing for this CB
    ref = [[MPCbRef alloc] init];
    ref->frame = aFrame;
    ref->index = cbIndex;
    ref->handlerAdded.store(false, std::memory_order_relaxed);
    objc_setAssociatedObject(aCb, &kCbKey, ref, OBJC_ASSOCIATION_RETAIN);
    [ref release];
    return static_cast<int32_t>(cbIndex);
}

struct SamplePlan
{
    bool sampling = false;
    id<MTLCounterSampleBuffer> sampleBuffer = nil;
    uint32_t bufferIndex = 0;
    uint32_t base = 0;
    uint32_t count = 0;
};

SamplePlan PlanSamples(const std::shared_ptr<FrameCapture>& aFrame, uint32_t aCount)
{
    SamplePlan plan;
    if (!ProfileCounterSamplingEnabled() || aCount == 0)
        return plan;
    const SampleAlloc alloc = ProfileAllocSamples(aFrame, aCount);
    if (!alloc.ok || !alloc.sampleBuffer)
        return plan;
    plan.sampling = true;
    plan.sampleBuffer = (id<MTLCounterSampleBuffer>)alloc.sampleBuffer;
    plan.bufferIndex = alloc.bufferIndex;
    plan.base = alloc.base;
    plan.count = aCount;
    return plan;
}

void AssociateEncoder(id aEnc, const std::shared_ptr<FrameCapture>& aFrame, uint32_t aIndex, EncoderInfo* aInfo)
{
    MPEncRef* ref = [[MPEncRef alloc] init];
    ref->frame = aFrame;
    ref->info = aInfo;
    ref->index = aIndex;
    objc_setAssociatedObject(aEnc, &kEncKey, ref, OBJC_ASSOCIATION_RETAIN);
    [ref release];
}

void FinishEncoder(id aEnc, const std::shared_ptr<FrameCapture>& aFrame, int32_t aCbIndex, const char* aType,
                   const SamplePlan& aPlan, const std::vector<AttachmentInfo>& aAttachments)
{
    if (!aEnc || !aFrame || aCbIndex < 0)
        return;
    EncoderInfo* info = nullptr;
    const uint32_t index =
        ProfileAddEncoder(aFrame, static_cast<uint32_t>(aCbIndex), aType, EncoderLabel(aEnc), aAttachments,
                          aPlan.sampling, aPlan.bufferIndex, aPlan.base, aPlan.count, &info);
    if (index == UINT32_MAX || !info)
        return;
    AssociateEncoder(aEnc, aFrame, index, info);
}

// --- sample-buffer attachments on a copied pass descriptor --------------------------
bool AttachRenderSamples(MTLRenderPassDescriptor* aDesc, id<MTLCounterSampleBuffer> aSampleBuffer, uint32_t aBase)
{
    for (int i = 0; i < 4; ++i)
    {
        MTLRenderPassSampleBufferAttachmentDescriptor* a = aDesc.sampleBufferAttachments[i];
        if (a.sampleBuffer == nil)
        {
            a.sampleBuffer = aSampleBuffer;
            a.startOfVertexSampleIndex = aBase;
            a.endOfVertexSampleIndex = aBase + 1;
            a.startOfFragmentSampleIndex = aBase + 2;
            a.endOfFragmentSampleIndex = aBase + 3;
            return true;
        }
    }
    return false;
}

bool AttachComputeSamples(MTLComputePassDescriptor* aDesc, id<MTLCounterSampleBuffer> aSampleBuffer, uint32_t aBase)
{
    for (int i = 0; i < 4; ++i)
    {
        MTLComputePassSampleBufferAttachmentDescriptor* a = aDesc.sampleBufferAttachments[i];
        if (a.sampleBuffer == nil)
        {
            a.sampleBuffer = aSampleBuffer;
            a.startOfEncoderSampleIndex = aBase;
            a.endOfEncoderSampleIndex = aBase + 1;
            return true;
        }
    }
    return false;
}

bool AttachBlitSamples(MTLBlitPassDescriptor* aDesc, id<MTLCounterSampleBuffer> aSampleBuffer, uint32_t aBase)
{
    for (int i = 0; i < 4; ++i)
    {
        MTLBlitPassSampleBufferAttachmentDescriptor* a = aDesc.sampleBufferAttachments[i];
        if (a.sampleBuffer == nil)
        {
            a.sampleBuffer = aSampleBuffer;
            a.startOfEncoderSampleIndex = aBase;
            a.endOfEncoderSampleIndex = aBase + 1;
            return true;
        }
    }
    return false;
}

bool AttachAccelSamples(MTLAccelerationStructurePassDescriptor* aDesc, id<MTLCounterSampleBuffer> aSampleBuffer,
                        uint32_t aBase)
{
    for (int i = 0; i < 4; ++i)
    {
        MTLAccelerationStructurePassSampleBufferAttachmentDescriptor* a = aDesc.sampleBufferAttachments[i];
        if (a.sampleBuffer == nil)
        {
            a.sampleBuffer = aSampleBuffer;
            a.startOfEncoderSampleIndex = aBase;
            a.endOfEncoderSampleIndex = aBase + 1;
            return true;
        }
    }
    return false;
}

bool AttachResourceStateSamples(MTLResourceStatePassDescriptor* aDesc, id<MTLCounterSampleBuffer> aSampleBuffer,
                                uint32_t aBase)
{
    for (int i = 0; i < 4; ++i)
    {
        MTLResourceStatePassSampleBufferAttachmentDescriptor* a = aDesc.sampleBufferAttachments[i];
        if (a.sampleBuffer == nil)
        {
            a.sampleBuffer = aSampleBuffer;
            a.startOfEncoderSampleIndex = aBase;
            a.endOfEncoderSampleIndex = aBase + 1;
            return true;
        }
    }
    return false;
}

// ---------------------------------------------------------------------------------
// Encoder creation hooks (command-buffer class). Only installed while profiling.
// ---------------------------------------------------------------------------------
Orig o_cbRender;
Orig o_cbParallel;
Orig o_cbCompute;
Orig o_cbComputeType;
Orig o_cbComputeDesc;
Orig o_cbBlit;
Orig o_cbBlitDesc;
Orig o_cbAccel;
Orig o_cbAccelDesc;
Orig o_cbResState;
Orig o_cbResStateDesc;
Orig o_parSub;

id CreateRenderEncoder(id self, SEL sel, id desc, Orig& aOrig)
{
    id callDesc = desc;
    id copy = nil;
    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    std::vector<AttachmentInfo> attachments;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame && desc)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                MTLRenderPassDescriptor* rp = (MTLRenderPassDescriptor*)desc;
                CollectAttachments(rp, attachments);
                plan = PlanSamples(frame, 4);
                if (plan.sampling)
                {
                    // The game's pass descriptor is never mutated: copy it and add the
                    // sample-buffer attachment to the copy only.
                    copy = [rp copy];
                    if (copy && AttachRenderSamples((MTLRenderPassDescriptor*)copy, plan.sampleBuffer, plan.base))
                    {
                        callDesc = copy;
                    }
                    else
                    {
                        if (copy)
                            [copy release];
                        copy = nil;
                        plan.sampling = false;
                    }
                }
            }
        }
    }
    catch (...)
    {
        if (copy)
            [copy release];
        copy = nil;
        callDesc = desc;
        plan.sampling = false;
        attachments.clear();
        frame.reset();
        cbIndex = -1;
    }

    id enc = ORIG(aOrig, ImpId1, self)(self, sel, callDesc);
    if (copy)
        [copy release];
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            FinishEncoder(enc, frame, cbIndex, "render", plan, attachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

id H_cbRender(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbRender, ImpId1, self)(self, sel, desc);
    return CreateRenderEncoder(self, sel, desc, o_cbRender);
}

id H_cbParallel(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbParallel, ImpId1, self)(self, sel, desc);
    return CreateRenderEncoder(self, sel, desc, o_cbParallel);
}

// Sub-encoders of a parallel render encoder count into the parent's record.
id H_parSub(id self, SEL sel)
{
    id enc = ORIG(o_parSub, ImpId, self)(self, sel);
    if (enc && !t_internal && ProfileIsActive())
    {
        try
        {
            MPEncRef* ref = (MPEncRef*)objc_getAssociatedObject(self, &kEncKey);
            if (ref)
                objc_setAssociatedObject(enc, &kEncKey, ref, OBJC_ASSOCIATION_RETAIN);
        }
        catch (...)
        {
        }
    }
    return enc;
}

id H_cbCompute(id self, SEL sel)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbCompute, ImpId, self)(self, sel);

    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    IMP origDesc = nullptr;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                    origDesc = FindImp(o_cbComputeDesc, self);
            }
        }
    }
    catch (...)
    {
        frame.reset();
        cbIndex = -1;
        plan = SamplePlan{};
        origDesc = nullptr;
    }

    if (origDesc && plan.sampling)
    {
        MTLComputePassDescriptor* pd = [[MTLComputePassDescriptor computePassDescriptor] retain];
        pd.dispatchType = MTLDispatchTypeSerial;
        if (!AttachComputeSamples(pd, plan.sampleBuffer, plan.base))
            plan.sampling = false;
        id enc = ((ImpId1)origDesc)(self, @selector(computeCommandEncoderWithDescriptor:), pd);
        [pd release];
        if (enc && frame && cbIndex >= 0)
        {
            try
            {
                FinishEncoder(enc, frame, cbIndex, "compute", plan, kNoAttachments);
            }
            catch (...)
            {
            }
        }
        return enc;
    }

    id enc = ORIG(o_cbCompute, ImpId, self)(self, sel);
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            plan.sampling = false;
            FinishEncoder(enc, frame, cbIndex, "compute", plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

id H_cbComputeType(id self, SEL sel, NSUInteger dispatchType)
{
    if (t_internal || !ProfileIsActive())
        return ((id(*)(id, SEL, NSUInteger))FindImp(o_cbComputeType, self))(self, sel, dispatchType);

    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    IMP origDesc = nullptr;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                    origDesc = FindImp(o_cbComputeDesc, self);
            }
        }
    }
    catch (...)
    {
        frame.reset();
        cbIndex = -1;
        plan = SamplePlan{};
        origDesc = nullptr;
    }

    if (origDesc && plan.sampling)
    {
        MTLComputePassDescriptor* pd = [[MTLComputePassDescriptor computePassDescriptor] retain];
        pd.dispatchType = (MTLDispatchType)dispatchType;
        if (!AttachComputeSamples(pd, plan.sampleBuffer, plan.base))
            plan.sampling = false;
        id enc = ((ImpId1)origDesc)(self, @selector(computeCommandEncoderWithDescriptor:), pd);
        [pd release];
        if (enc && frame && cbIndex >= 0)
        {
            try
            {
                FinishEncoder(enc, frame, cbIndex, "compute", plan, kNoAttachments);
            }
            catch (...)
            {
            }
        }
        return enc;
    }

    id enc = ((id(*)(id, SEL, MTLDispatchType))FindImp(o_cbComputeType, self))(self, sel,
                                                                               (MTLDispatchType)dispatchType);
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            plan.sampling = false;
            FinishEncoder(enc, frame, cbIndex, "compute", plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

// Shared by the descriptor-based encoder hooks (compute, blit, accel, resource-state).
// Copies the game's pass descriptor, adds the sample-buffer attachment to the copy,
// calls the original with the copy and releases it again.
template <class Desc, class AttachFn>
id CreateDescriptorEncoder(id self, SEL sel, id desc, Orig& aOrig, const char* aType, AttachFn aAttach)
{
    if (!desc)
        return ORIG(aOrig, ImpId1, self)(self, sel, desc);

    id callDesc = desc;
    id copy = nil;
    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                {
                    copy = [desc copy];
                    if (copy && aAttach((Desc*)copy, plan.sampleBuffer, plan.base))
                    {
                        callDesc = copy;
                    }
                    else
                    {
                        if (copy)
                            [copy release];
                        copy = nil;
                        plan.sampling = false;
                    }
                }
            }
        }
    }
    catch (...)
    {
        if (copy)
            [copy release];
        copy = nil;
        callDesc = desc;
        plan.sampling = false;
        frame.reset();
        cbIndex = -1;
    }

    id enc = ORIG(aOrig, ImpId1, self)(self, sel, callDesc);
    if (copy)
        [copy release];
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            FinishEncoder(enc, frame, cbIndex, aType, plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

id H_cbComputeDesc(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbComputeDesc, ImpId1, self)(self, sel, desc);
    return CreateDescriptorEncoder<MTLComputePassDescriptor>(self, sel, desc, o_cbComputeDesc, "compute",
                                                             &AttachComputeSamples);
}

id H_cbBlitDesc(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbBlitDesc, ImpId1, self)(self, sel, desc);
    return CreateDescriptorEncoder<MTLBlitPassDescriptor>(self, sel, desc, o_cbBlitDesc, "blit", &AttachBlitSamples);
}

id H_cbAccelDesc(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbAccelDesc, ImpId1, self)(self, sel, desc);
    return CreateDescriptorEncoder<MTLAccelerationStructurePassDescriptor>(self, sel, desc, o_cbAccelDesc, "accel",
                                                                           &AttachAccelSamples);
}

id H_cbResStateDesc(id self, SEL sel, id desc)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbResStateDesc, ImpId1, self)(self, sel, desc);
    return CreateDescriptorEncoder<MTLResourceStatePassDescriptor>(self, sel, desc, o_cbResStateDesc, "resource-state",
                                                                    &AttachResourceStateSamples);
}

// Descriptor-less blit: becomes blitCommandEncoderWithDescriptor: while sampling.
id H_cbBlit(id self, SEL sel)
{
    if (t_internal || !ProfileIsActive())
        return ORIG(o_cbBlit, ImpId, self)(self, sel);

    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    IMP origDesc = nullptr;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                    origDesc = FindImp(o_cbBlitDesc, self);
            }
        }
    }
    catch (...)
    {
        frame.reset();
        cbIndex = -1;
        plan = SamplePlan{};
        origDesc = nullptr;
    }

    if (origDesc && plan.sampling)
    {
        MTLBlitPassDescriptor* pd = [[MTLBlitPassDescriptor blitPassDescriptor] retain];
        if (!AttachBlitSamples(pd, plan.sampleBuffer, plan.base))
            plan.sampling = false;
        if (plan.sampling)
        {
            id enc = ((ImpId1)origDesc)(self, @selector(blitCommandEncoderWithDescriptor:), pd);
            [pd release];
            if (enc && frame && cbIndex >= 0)
            {
                try
                {
                    FinishEncoder(enc, frame, cbIndex, "blit", plan, kNoAttachments);
                }
                catch (...)
                {
                }
            }
            return enc;
        }
        [pd release];
    }

    id enc = ORIG(o_cbBlit, ImpId, self)(self, sel);
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            plan.sampling = false;
            FinishEncoder(enc, frame, cbIndex, "blit", plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

// Descriptor-less acceleration-structure encoder: becomes the WithDescriptor: form while sampling.
id H_cbAccel(id self, SEL sel)
{
    if (t_internal || !ProfileIsActive() || !g_classes.accel)
        return ORIG(o_cbAccel, ImpId, self)(self, sel);

    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    IMP origDesc = nullptr;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                    origDesc = FindImp(o_cbAccelDesc, self);
            }
        }
    }
    catch (...)
    {
        frame.reset();
        cbIndex = -1;
        plan = SamplePlan{};
        origDesc = nullptr;
    }

    if (origDesc && plan.sampling)
    {
        MTLAccelerationStructurePassDescriptor* pd =
            [[MTLAccelerationStructurePassDescriptor accelerationStructurePassDescriptor] retain];
        if (!AttachAccelSamples(pd, plan.sampleBuffer, plan.base))
            plan.sampling = false;
        if (plan.sampling)
        {
            id enc = ((ImpId1)origDesc)(self, @selector(accelerationStructureCommandEncoderWithDescriptor:), pd);
            [pd release];
            if (enc && frame && cbIndex >= 0)
            {
                try
                {
                    FinishEncoder(enc, frame, cbIndex, "accel", plan, kNoAttachments);
                }
                catch (...)
                {
                }
            }
            return enc;
        }
        [pd release];
    }

    id enc = ORIG(o_cbAccel, ImpId, self)(self, sel);
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            plan.sampling = false;
            FinishEncoder(enc, frame, cbIndex, "accel", plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

// Descriptor-less resource-state encoder: becomes the WithDescriptor: form while sampling.
id H_cbResState(id self, SEL sel)
{
    if (t_internal || !ProfileIsActive() || !g_classes.resourceState)
        return ORIG(o_cbResState, ImpId, self)(self, sel);

    std::shared_ptr<FrameCapture> frame;
    int32_t cbIndex = -1;
    SamplePlan plan;
    IMP origDesc = nullptr;
    try
    {
        frame = ProfileCurrentFrame();
        if (frame)
        {
            cbIndex = EnsureCbRef(self, frame);
            if (cbIndex >= 0)
            {
                plan = PlanSamples(frame, 2);
                if (plan.sampling)
                    origDesc = FindImp(o_cbResStateDesc, self);
            }
        }
    }
    catch (...)
    {
        frame.reset();
        cbIndex = -1;
        plan = SamplePlan{};
        origDesc = nullptr;
    }

    if (origDesc && plan.sampling)
    {
        MTLResourceStatePassDescriptor* pd = [[MTLResourceStatePassDescriptor resourceStatePassDescriptor] retain];
        if (!AttachResourceStateSamples(pd, plan.sampleBuffer, plan.base))
            plan.sampling = false;
        if (plan.sampling)
        {
            id enc = ((ImpId1)origDesc)(self, @selector(resourceStateCommandEncoderWithDescriptor:), pd);
            [pd release];
            if (enc && frame && cbIndex >= 0)
            {
                try
                {
                    FinishEncoder(enc, frame, cbIndex, "resource-state", plan, kNoAttachments);
                }
                catch (...)
                {
                }
            }
            return enc;
        }
        [pd release];
    }

    id enc = ORIG(o_cbResState, ImpId, self)(self, sel);
    if (enc && frame && cbIndex >= 0)
    {
        try
        {
            plan.sampling = false;
            FinishEncoder(enc, frame, cbIndex, "resource-state", plan, kNoAttachments);
        }
        catch (...)
        {
        }
    }
    return enc;
}

// Any other zero-argument encoder factory found on the command-buffer class is
// recorded as type "other" without timestamps.
constexpr int kMaxOtherHooks = 16;
struct OtherHook
{
    SEL sel = nullptr;
    Orig orig;
};
OtherHook g_otherHooks[kMaxOtherHooks];
std::atomic<int> g_otherHookCount{0};

id H_cbOther(id self, SEL sel)
{
    id enc = nil;
    const int count = g_otherHookCount.load(std::memory_order_acquire);
    for (int i = 0; i < count; ++i)
    {
        if (g_otherHooks[i].sel == sel)
        {
            IMP imp = FindImp(g_otherHooks[i].orig, self);
            if (imp)
                enc = ((ImpId)imp)(self, sel);
            break;
        }
    }
    if (enc && !t_internal && ProfileIsActive())
    {
        try
        {
            std::shared_ptr<FrameCapture> frame = ProfileCurrentFrame();
            if (frame)
            {
                const int32_t cbIndex = EnsureCbRef(self, frame);
                if (cbIndex >= 0)
                {
                    SamplePlan plan;
                    FinishEncoder(enc, frame, cbIndex, "other", plan, kNoAttachments);
                }
            }
        }
        catch (...)
        {
        }
    }
    return enc;
}

// ---------------------------------------------------------------------------------
// Encoder-side hooks: pipeline-state labels and draw/dispatch call counts.
// ---------------------------------------------------------------------------------
Orig o_setRps;
Orig o_setCps;

void NotePipeline(id aEncoder, id aPipelineState)
{
    if (!aPipelineState)
        return;
    MPEncRef* ref = (MPEncRef*)objc_getAssociatedObject(aEncoder, &kEncKey);
    if (!ref || !ref->frame || !ref->info)
        return;
    FrameCapture* frame = ref->frame.get();
    EncoderInfo* info = ref->info;
    info->pipelineSets.fetch_add(1, std::memory_order_relaxed);
    if (info->pipelineCount.load(std::memory_order_relaxed) >= 3)
        return;
    NSString* label = [(id<MTLResource>)aPipelineState label];
    if (label.length == 0)
        label = (NSString*)objc_getAssociatedObject(aPipelineState, &kPsoNameKey);
    const char* utf8 = label ? label.UTF8String : "";
    std::lock_guard<std::mutex> lock(frame->mutex);
    const uint32_t n = info->pipelineCount.load(std::memory_order_relaxed);
    if (n >= 3)
        return;
    for (uint32_t i = 0; i < n; ++i)
    {
        if (info->pipelines[i] == utf8)
            return;
    }
    info->pipelines[n] = utf8;
    info->pipelineCount.store(n + 1, std::memory_order_release);
}

void NoteDrawCall(id aEncoder)
{
    MPEncRef* ref = (MPEncRef*)objc_getAssociatedObject(aEncoder, &kEncKey);
    if (ref && ref->info)
        ref->info->draws.fetch_add(1, std::memory_order_relaxed);
}

// aKind: kDispatchGroups (aGrid = threadgroup count), kDispatchThreads (aGrid = total
// threads) or kDispatchIndirect (aGrid null: the size lives in a GPU buffer).
void NoteDispatchCall(id aEncoder, uint8_t aKind, const MTLSize* aGrid, const MTLSize* aTpg)
{
    MPEncRef* ref = (MPEncRef*)objc_getAssociatedObject(aEncoder, &kEncKey);
    if (!ref || !ref->info)
        return;
    EncoderInfo* info = ref->info;
    const uint32_t slot = info->dispatches.fetch_add(1, std::memory_order_relaxed);
    if (slot < kMaxDispatchDims)
    {
        DispatchDims& d = info->dispatchDims[slot];
        d.kind = aKind;
        d.groups[0] = aGrid ? static_cast<uint32_t>(aGrid->width) : 0;
        d.groups[1] = aGrid ? static_cast<uint32_t>(aGrid->height) : 0;
        d.groups[2] = aGrid ? static_cast<uint32_t>(aGrid->depth) : 0;
        d.threads[0] = aTpg ? static_cast<uint32_t>(aTpg->width) : 0;
        d.threads[1] = aTpg ? static_cast<uint32_t>(aTpg->height) : 0;
        d.threads[2] = aTpg ? static_cast<uint32_t>(aTpg->depth) : 0;
        info->dispatchDimCount.fetch_add(1, std::memory_order_release);
    }
}

void H_setRps(id self, SEL sel, id pipelineState)
{
    if (!t_internal)
    {
        try
        {
            if (ProfileIsActive())
                NotePipeline(self, pipelineState);
        }
        catch (...)
        {
        }
    }
    ORIG(o_setRps, void (*)(id, SEL, id), self)(self, sel, pipelineState);
}

void H_setCps(id self, SEL sel, id pipelineState)
{
    if (!t_internal)
    {
        try
        {
            if (ProfileIsActive())
                NotePipeline(self, pipelineState);
        }
        catch (...)
        {
        }
    }
    ORIG(o_setCps, void (*)(id, SEL, id), self)(self, sel, pipelineState);
}

// Draw selectors (count only; every hook calls the original with its exact signature).
#define MW_DRAW_HOOK(aName, aOrig, aParams, aArgs)                                                                  \
    Orig aOrig;                                                                                                     \
    void aName aParams                                                                                              \
    {                                                                                                               \
        if (!t_internal)                                                                                            \
        {                                                                                                           \
            try                                                                                                     \
            {                                                                                                       \
                if (ProfileIsActive())                                                                              \
                    NoteDrawCall(self);                                                                             \
            }                                                                                                       \
            catch (...)                                                                                             \
            {                                                                                                       \
            }                                                                                                       \
        }                                                                                                           \
        ORIG(aOrig, void (*) aParams, self) aArgs;                                                                  \
    }

#define MW_DISPATCH_HOOK(aName, aOrig, aParams, aArgs, aKind, aGrid, aTpg)                                          \
    Orig aOrig;                                                                                                     \
    void aName aParams                                                                                              \
    {                                                                                                               \
        if (!t_internal)                                                                                            \
        {                                                                                                           \
            try                                                                                                     \
            {                                                                                                       \
                if (ProfileIsActive())                                                                              \
                    NoteDispatchCall(self, aKind, aGrid, aTpg);                                                     \
            }                                                                                                       \
            catch (...)                                                                                             \
            {                                                                                                       \
            }                                                                                                       \
        }                                                                                                           \
        ORIG(aOrig, void (*) aParams, self) aArgs;                                                                  \
    }

MW_DRAW_HOOK(H_drawPrimitives1, o_drawPrimitives1, (id self, SEL sel, NSUInteger type, NSUInteger start, NSUInteger count),
             (self, sel, type, start, count))
MW_DRAW_HOOK(H_drawPrimitives2, o_drawPrimitives2,
             (id self, SEL sel, NSUInteger type, NSUInteger start, NSUInteger count, NSUInteger instances),
             (self, sel, type, start, count, instances))
MW_DRAW_HOOK(H_drawPrimitives3, o_drawPrimitives3,
             (id self, SEL sel, NSUInteger type, NSUInteger start, NSUInteger count, NSUInteger instances,
              NSUInteger baseInstance),
             (self, sel, type, start, count, instances, baseInstance))
MW_DRAW_HOOK(H_drawPrimitivesIndirect, o_drawPrimitivesIndirect,
             (id self, SEL sel, NSUInteger type, id indirectBuffer, NSUInteger offset),
             (self, sel, type, indirectBuffer, offset))
MW_DRAW_HOOK(H_drawIndexed1, o_drawIndexed1,
             (id self, SEL sel, NSUInteger type, NSUInteger indexCount, NSUInteger indexType, id indexBuffer,
              NSUInteger indexBufferOffset),
             (self, sel, type, indexCount, indexType, indexBuffer, indexBufferOffset))
MW_DRAW_HOOK(H_drawIndexed2, o_drawIndexed2,
             (id self, SEL sel, NSUInteger type, NSUInteger indexCount, NSUInteger indexType, id indexBuffer,
              NSUInteger indexBufferOffset, NSUInteger instances),
             (self, sel, type, indexCount, indexType, indexBuffer, indexBufferOffset, instances))
MW_DRAW_HOOK(H_drawIndexed3, o_drawIndexed3,
             (id self, SEL sel, NSUInteger type, NSUInteger indexCount, NSUInteger indexType, id indexBuffer,
              NSUInteger indexBufferOffset, NSUInteger instances, NSInteger baseVertex, NSUInteger baseInstance),
             (self, sel, type, indexCount, indexType, indexBuffer, indexBufferOffset, instances, baseVertex,
              baseInstance))
MW_DRAW_HOOK(H_drawIndexedIndirect, o_drawIndexedIndirect,
             (id self, SEL sel, NSUInteger type, NSUInteger indexType, id indexBuffer, NSUInteger indexBufferOffset,
              id indirectBuffer, NSUInteger indirectBufferOffset),
             (self, sel, type, indexType, indexBuffer, indexBufferOffset, indirectBuffer, indirectBufferOffset))
MW_DRAW_HOOK(H_drawMeshThreadgroups, o_drawMeshThreadgroups,
             (id self, SEL sel, MTLSize threadgroups, MTLSize threadsPerObject, MTLSize threadsPerMesh),
             (self, sel, threadgroups, threadsPerObject, threadsPerMesh))
MW_DRAW_HOOK(H_drawMeshThreadgroupsIndirect, o_drawMeshThreadgroupsIndirect,
             (id self, SEL sel, id indirectBuffer, NSUInteger offset, MTLSize threadsPerObject, MTLSize threadsPerMesh),
             (self, sel, indirectBuffer, offset, threadsPerObject, threadsPerMesh))

MW_DISPATCH_HOOK(H_dispatchThreadgroups, o_dispatchThreadgroups,
                 (id self, SEL sel, MTLSize threadgroups, MTLSize threadsPerThreadgroup),
                 (self, sel, threadgroups, threadsPerThreadgroup), kDispatchGroups, &threadgroups,
                 &threadsPerThreadgroup)
MW_DISPATCH_HOOK(H_dispatchThreads, o_dispatchThreads, (id self, SEL sel, MTLSize threads, MTLSize threadsPerThreadgroup),
                 (self, sel, threads, threadsPerThreadgroup), kDispatchThreads, &threads, &threadsPerThreadgroup)
MW_DISPATCH_HOOK(H_dispatchThreadgroupsIndirect, o_dispatchThreadgroupsIndirect,
                 (id self, SEL sel, id indirectBuffer, NSUInteger offset, MTLSize threadsPerThreadgroup),
                 (self, sel, indirectBuffer, offset, threadsPerThreadgroup), kDispatchIndirect, nullptr,
                 &threadsPerThreadgroup)

#undef MW_DRAW_HOOK
#undef MW_DISPATCH_HOOK

// ---------------------------------------------------------------------------------
// Install / uninstall.
// ---------------------------------------------------------------------------------
const SEL kKnownEncoderSels[] = {
    @selector(renderCommandEncoderWithDescriptor:),
    @selector(parallelRenderCommandEncoderWithDescriptor:),
    @selector(computeCommandEncoder),
    @selector(computeCommandEncoderWithDispatchType:),
    @selector(computeCommandEncoderWithDescriptor:),
    @selector(blitCommandEncoder),
    @selector(blitCommandEncoderWithDescriptor:),
    @selector(accelerationStructureCommandEncoder),
    @selector(accelerationStructureCommandEncoderWithDescriptor:),
    @selector(resourceStateCommandEncoder),
    @selector(resourceStateCommandEncoderWithDescriptor:),
};

void ScanOtherEncoderSelectors()
{
    Class cb = g_classes.commandBuffer;
    if (!cb)
        return;
    std::vector<SEL> found;
    for (Class c = cb; c && c != [NSObject class]; c = class_getSuperclass(c))
    {
        unsigned int count = 0;
        Method* methods = class_copyMethodList(c, &count);
        for (unsigned int i = 0; i < count; ++i)
        {
            SEL sel = method_getName(methods[i]);
            const char* name = sel_getName(sel);
            if (!name || !std::strstr(name, "CommandEncoder") || std::strchr(name, ':'))
                continue;
            if (method_getNumberOfArguments(methods[i]) != 2)
                continue;
            char ret[16] = {0};
            method_getReturnType(methods[i], ret, sizeof(ret));
            if (ret[0] != '@')
                continue;
            bool known = false;
            for (SEL k : kKnownEncoderSels)
            {
                if (k == sel)
                {
                    known = true;
                    break;
                }
            }
            if (known)
                continue;
            if (std::find(found.begin(), found.end(), sel) != found.end())
                continue;
            found.push_back(sel);
        }
        if (methods)
            std::free(methods);
    }

    for (SEL sel : found)
    {
        int index = -1;
        const int count = g_otherHookCount.load(std::memory_order_relaxed);
        for (int i = 0; i < count; ++i)
        {
            if (g_otherHooks[i].sel == sel)
            {
                index = i;
                break;
            }
        }
        if (index < 0)
        {
            if (count >= kMaxOtherHooks)
                continue;
            index = count;
            g_otherHooks[index].sel = sel;
            g_otherHookCount.store(index + 1, std::memory_order_release);
        }
        if (Hook(cb, sel, (IMP)H_cbOther, g_otherHooks[index].orig, false))
            Log("profiling hook: unknown encoder factory -[%s %s] recorded as type other", class_getName(cb),
                sel_getName(sel));
    }
}

void HookRenderEncoderClass(Class aClass, int& aOk, int& aTotal)
{
    if (!aClass)
        return;
    auto H = [&](SEL aSel, IMP aImp, Orig& aOrig) {
        ++aTotal;
        if (Hook(aClass, aSel, aImp, aOrig, false))
            ++aOk;
    };
    H(@selector(setRenderPipelineState:), (IMP)H_setRps, o_setRps);
    H(@selector(drawPrimitives:vertexStart:vertexCount:), (IMP)H_drawPrimitives1, o_drawPrimitives1);
    H(@selector(drawPrimitives:vertexStart:vertexCount:instanceCount:), (IMP)H_drawPrimitives2, o_drawPrimitives2);
    H(@selector(drawPrimitives:vertexStart:vertexCount:instanceCount:baseInstance:), (IMP)H_drawPrimitives3,
      o_drawPrimitives3);
    H(@selector(drawPrimitives:indirectBuffer:indirectBufferOffset:), (IMP)H_drawPrimitivesIndirect,
      o_drawPrimitivesIndirect);
    H(@selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:), (IMP)H_drawIndexed1,
      o_drawIndexed1);
    H(@selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:),
      (IMP)H_drawIndexed2, o_drawIndexed2);
    H(@selector(drawIndexedPrimitives:indexCount:indexType:indexBuffer:indexBufferOffset:instanceCount:baseVertex:
                                                  baseInstance:),
      (IMP)H_drawIndexed3, o_drawIndexed3);
    H(@selector(drawIndexedPrimitives:indexType:indexBuffer:indexBufferOffset:indirectBuffer:indirectBufferOffset:),
      (IMP)H_drawIndexedIndirect, o_drawIndexedIndirect);
    H(@selector(drawMeshThreadgroups:threadsPerObjectThreadgroup:threadsPerMeshThreadgroup:), (IMP)H_drawMeshThreadgroups,
      o_drawMeshThreadgroups);
    H(@selector(drawMeshThreadgroupsWithIndirectBuffer:indirectBufferOffset:threadsPerObjectThreadgroup:
                                                                 threadsPerMeshThreadgroup:),
      (IMP)H_drawMeshThreadgroupsIndirect, o_drawMeshThreadgroupsIndirect);
}

void HookComputeEncoderClass(Class aClass, int& aOk, int& aTotal)
{
    if (!aClass)
        return;
    auto H = [&](SEL aSel, IMP aImp, Orig& aOrig) {
        ++aTotal;
        if (Hook(aClass, aSel, aImp, aOrig, false))
            ++aOk;
    };
    H(@selector(setComputePipelineState:), (IMP)H_setCps, o_setCps);
    H(@selector(dispatchThreadgroups:threadsPerThreadgroup:), (IMP)H_dispatchThreadgroups, o_dispatchThreadgroups);
    H(@selector(dispatchThreads:threadsPerThreadgroup:), (IMP)H_dispatchThreads, o_dispatchThreads);
    H(@selector(dispatchThreadgroupsWithIndirectBuffer:indirectBufferOffset:threadsPerThreadgroup:),
      (IMP)H_dispatchThreadgroupsIndirect, o_dispatchThreadgroupsIndirect);
}

} // namespace

namespace mwobs
{

// ---------------------------------------------------------------------------------
// Pipeline naming. The game creates its pipelines without labels, so a profile could
// only show "pso:-". The device's pipeline factories are hooked (always on: pipeline
// creation is rare) and each new pipeline gets its shader function names attached as
// an associated object, e.g. "vs=vs_main_123 fs=ps_main_456" or "cs=cs_main_789".
// Asynchronous factories get a wrapping completion handler that tags the pipeline
// before the game's handler sees it. Naming never changes the pipeline.
// ---------------------------------------------------------------------------------

NSString* RenderPipelineName(MTLRenderPipelineDescriptor* aDesc)
{
    if (!aDesc)
        return nil;
    NSString* vs = aDesc.vertexFunction.name;
    NSString* fs = aDesc.fragmentFunction.name;
    if (vs.length == 0 && fs.length == 0)
        return aDesc.label.length ? aDesc.label : nil;
    return [NSString stringWithFormat:@"vs=%@ fs=%@", vs.length ? vs : @"-", fs.length ? fs : @"-"];
}

NSString* ComputePipelineName(id<MTLFunction> aFunction)
{
    NSString* cs = aFunction.name;
    return cs.length ? [NSString stringWithFormat:@"cs=%@", cs] : nil;
}

void TagPipeline(id aPipeline, NSString* aName)
{
    if (!aPipeline || !aName.length)
        return;
    objc_setAssociatedObject(aPipeline, &kPsoNameKey, aName, OBJC_ASSOCIATION_COPY_NONATOMIC);
}

using RpsHandler = void (^)(id, NSError*);
using RpsReflHandler = void (^)(id, id, NSError*);

Orig o_newRps;
Orig o_newRpsRefl;
Orig o_newRpsAsync;
Orig o_newRpsReflAsync;
Orig o_newCpsFn;
Orig o_newCpsFnRefl;
Orig o_newCpsFnAsync;
Orig o_newCpsFnReflAsync;
Orig o_newCpsDescRefl;
Orig o_newCpsDescReflAsync;

id H_newRps(id self, SEL sel, id desc, NSError** err)
{
    id pso = ORIG(o_newRps, id (*)(id, SEL, id, NSError**), self)(self, sel, desc, err);
    if (!t_internal)
    {
        try { TagPipeline(pso, RenderPipelineName((MTLRenderPipelineDescriptor*)desc)); } catch (...) {}
    }
    return pso;
}

id H_newRpsRefl(id self, SEL sel, id desc, NSUInteger options, id* reflection, NSError** err)
{
    id pso = ORIG(o_newRpsRefl, id (*)(id, SEL, id, NSUInteger, id*, NSError**), self)(self, sel, desc, options,
                                                                                         reflection, err);
    if (!t_internal)
    {
        try { TagPipeline(pso, RenderPipelineName((MTLRenderPipelineDescriptor*)desc)); } catch (...) {}
    }
    return pso;
}

void H_newRpsAsync(id self, SEL sel, id desc, RpsHandler handler)
{
    NSString* name = nil;
    if (!t_internal)
    {
        try { name = RenderPipelineName((MTLRenderPipelineDescriptor*)desc); } catch (...) { name = nil; }
    }
    RpsHandler use = handler;
    if (name.length && handler)
    {
        NSString* captured = [name copy];
        RpsHandler original = [handler copy];
        use = [[^(id pso, NSError* e) {
            TagPipeline(pso, captured);
            original(pso, e);
        } copy] autorelease];
        [captured autorelease];
        [original autorelease];
    }
    ORIG(o_newRpsAsync, void (*)(id, SEL, id, RpsHandler), self)(self, sel, desc, use);
}

void H_newRpsReflAsync(id self, SEL sel, id desc, NSUInteger options, RpsReflHandler handler)
{
    NSString* name = nil;
    if (!t_internal)
    {
        try { name = RenderPipelineName((MTLRenderPipelineDescriptor*)desc); } catch (...) { name = nil; }
    }
    RpsReflHandler use = handler;
    if (name.length && handler)
    {
        NSString* captured = [name copy];
        RpsReflHandler original = [handler copy];
        use = [[^(id pso, id refl, NSError* e) {
            TagPipeline(pso, captured);
            original(pso, refl, e);
        } copy] autorelease];
        [captured autorelease];
        [original autorelease];
    }
    ORIG(o_newRpsReflAsync, void (*)(id, SEL, id, NSUInteger, RpsReflHandler), self)(self, sel, desc, options, use);
}

id H_newCpsFn(id self, SEL sel, id fn, NSError** err)
{
    id pso = ORIG(o_newCpsFn, id (*)(id, SEL, id, NSError**), self)(self, sel, fn, err);
    if (!t_internal)
    {
        try { TagPipeline(pso, ComputePipelineName((id<MTLFunction>)fn)); } catch (...) {}
    }
    return pso;
}

id H_newCpsFnRefl(id self, SEL sel, id fn, NSUInteger options, id* reflection, NSError** err)
{
    id pso = ORIG(o_newCpsFnRefl, id (*)(id, SEL, id, NSUInteger, id*, NSError**), self)(self, sel, fn, options,
                                                                                           reflection, err);
    if (!t_internal)
    {
        try { TagPipeline(pso, ComputePipelineName((id<MTLFunction>)fn)); } catch (...) {}
    }
    return pso;
}

void H_newCpsFnAsync(id self, SEL sel, id fn, RpsHandler handler)
{
    NSString* name = nil;
    if (!t_internal)
    {
        try { name = ComputePipelineName((id<MTLFunction>)fn); } catch (...) { name = nil; }
    }
    RpsHandler use = handler;
    if (name.length && handler)
    {
        NSString* captured = [name copy];
        RpsHandler original = [handler copy];
        use = [[^(id pso, NSError* e) {
            TagPipeline(pso, captured);
            original(pso, e);
        } copy] autorelease];
        [captured autorelease];
        [original autorelease];
    }
    ORIG(o_newCpsFnAsync, void (*)(id, SEL, id, RpsHandler), self)(self, sel, fn, use);
}

void H_newCpsFnReflAsync(id self, SEL sel, id fn, NSUInteger options, RpsReflHandler handler)
{
    NSString* name = nil;
    if (!t_internal)
    {
        try { name = ComputePipelineName((id<MTLFunction>)fn); } catch (...) { name = nil; }
    }
    RpsReflHandler use = handler;
    if (name.length && handler)
    {
        NSString* captured = [name copy];
        RpsReflHandler original = [handler copy];
        use = [[^(id pso, id refl, NSError* e) {
            TagPipeline(pso, captured);
            original(pso, refl, e);
        } copy] autorelease];
        [captured autorelease];
        [original autorelease];
    }
    ORIG(o_newCpsFnReflAsync, void (*)(id, SEL, id, NSUInteger, RpsReflHandler), self)(self, sel, fn, options, use);
}

id H_newCpsDescRefl(id self, SEL sel, id desc, NSUInteger options, id* reflection, NSError** err)
{
    id pso = ORIG(o_newCpsDescRefl, id (*)(id, SEL, id, NSUInteger, id*, NSError**), self)(self, sel, desc, options,
                                                                                             reflection, err);
    if (!t_internal)
    {
        try { TagPipeline(pso, ComputePipelineName(((MTLComputePipelineDescriptor*)desc).computeFunction)); } catch (...) {}
    }
    return pso;
}

void H_newCpsDescReflAsync(id self, SEL sel, id desc, NSUInteger options, RpsReflHandler handler)
{
    NSString* name = nil;
    if (!t_internal)
    {
        try { name = ComputePipelineName(((MTLComputePipelineDescriptor*)desc).computeFunction); } catch (...) { name = nil; }
    }
    RpsReflHandler use = handler;
    if (name.length && handler)
    {
        NSString* captured = [name copy];
        RpsReflHandler original = [handler copy];
        use = [[^(id pso, id refl, NSError* e) {
            TagPipeline(pso, captured);
            original(pso, refl, e);
        } copy] autorelease];
        [captured autorelease];
        [original autorelease];
    }
    ORIG(o_newCpsDescReflAsync, void (*)(id, SEL, id, NSUInteger, RpsReflHandler), self)(self, sel, desc, options, use);
}

// ---------------------------------------------------------------------------------
// MetalFX frame interpolator observation (v0.3, always on, logs only). The factory on
// MTLFXFrameInterpolatorDescriptor is hooked to log the descriptor the game passes, and
// the returned interpolator's class gets an encodeToCommandBuffer: hook that logs the
// properties of the first encodes. Nothing is changed.
// ---------------------------------------------------------------------------------
Orig o_fiNew;
Orig o_fiNewCompiler;
Orig o_fiEncode;

// Name for a pixel format in log lines; never null (unknown formats print their id).
std::string FormatText(NSInteger aFormat)
{
    if (aFormat == 0)
        return "none";
    if (const char* name = PixelFormatName(aFormat))
        return name;
    return "id" + std::to_string(static_cast<long long>(aFormat));
}

std::string TextureSummary(id<MTLTexture> aTexture)
{
    if (!aTexture)
        return "nil";
    char buf[96];
    std::snprintf(buf, sizeof(buf), "%s %lux%lu", FormatText(static_cast<NSInteger>(aTexture.pixelFormat)).c_str(),
                  static_cast<unsigned long>(aTexture.width), static_cast<unsigned long>(aTexture.height));
    return buf;
}

// --- v0.4 motion experiment (opt-in, saves no GPU time) ---------------------------------------------------------------
char kFiScalerKey;    // interpolator -> the upscaler whose motion vectors it gets (retained)
char kFiMotionFmtKey; // interpolator -> NSNumber motion pixel format it was created with
char kFiZeroKey;      // interpolator -> private zero-motion texture (fallback), lazily made
char kFiLogCountKey;  // interpolator -> NSNumber encode-log count (per-interpolator cap of 3)
std::atomic<uint64_t> g_motionPatched{0};
std::atomic<uint64_t> g_motionSubstituted{0};
std::atomic<uint64_t> g_motionFallback{0};
std::atomic<int> g_motionLogs{0};

// Upscaler motion format, or 0 when the object does not look like a temporal scaler.
NSInteger ScalerMotionFormat(id aScaler)
{
    if (!aScaler || ![aScaler respondsToSelector:@selector(motionTextureFormat)])
        return 0;
    return static_cast<NSInteger>(((id<MTLFXTemporalScaler>)aScaler).motionTextureFormat);
}

// Creates the interpolator through aCreate. With the experiment on and a descriptor that has
// no motion format but an attached upscaler, a copy with the upscaler's motion format is
// tried first; MetalFX returning nil falls back to the game's untouched descriptor.
id CreateInterpolator(id aDesc, const std::function<id(id)>& aCreate)
{
    if (@available(macOS 26.0, *))
    {
        MTLFXFrameInterpolatorDescriptor* d = (MTLFXFrameInterpolatorDescriptor*)aDesc;
        const NSInteger scalerFormat = d ? ScalerMotionFormat(d.scaler) : 0;
        if (GetConfig().fgMotionFromScaler && d && d.motionTextureFormat == MTLPixelFormatInvalid && scalerFormat)
        {
            MTLFXFrameInterpolatorDescriptor* patched = [d copy];
            patched.motionTextureFormat = static_cast<MTLPixelFormat>(scalerFormat);
            id result = aCreate(patched);
            id scaler = d.scaler;
            [patched release];
            if (result)
            {
                objc_setAssociatedObject(result, &kFiScalerKey, scaler, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
                objc_setAssociatedObject(result, &kFiMotionFmtKey, @(scalerFormat), OBJC_ASSOCIATION_RETAIN_NONATOMIC);
                g_motionPatched.fetch_add(1, std::memory_order_relaxed);
                Log("fg motion fix: interpolator created with the upscaler's motion format %s",
                    FormatText(scalerFormat).c_str());
                return result;
            }
            Warn("fg motion fix: MetalFX refused the descriptor with motion format %s; created the game's "
                 "original interpolator instead",
                 FormatText(scalerFormat).c_str());
        }
        else if (GetConfig().fgMotionFromScaler)
        {
            Log("fg motion fix: not applied (descriptor motion format %s, upscaler motion format %s)",
                d ? FormatText(d.motionTextureFormat).c_str() : "?", FormatText(scalerFormat).c_str());
        }
    }
    return aCreate(aDesc);
}

struct ZeroMotionTexture
{
    id<MTLTexture> texture = nil;
    bool needsClear = false;
};

// Zero-motion texture matching aLike's size, cached on the interpolator. Only a device
// allocation happens here; the clear is encoded by the caller into the game's command
// buffer being encoded (no private queue, no waitUntilCompleted on the encode thread).
ZeroMotionTexture EnsureZeroMotionTexture(id aInterpolator, id<MTLTexture> aLike, MTLPixelFormat aFormat)
{
    ZeroMotionTexture out;
    id<MTLTexture> zero = (id<MTLTexture>)objc_getAssociatedObject(aInterpolator, &kFiZeroKey);
    if (zero && aLike && zero.width == aLike.width && zero.height == aLike.height)
    {
        out.texture = zero;
        return out;
    }
    if (!aLike || !g_device)
        return out;
    InternalGuard guard;
    MTLTextureDescriptor* td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:aFormat
                                                                                   width:aLike.width
                                                                                  height:aLike.height
                                                                               mipmapped:NO];
    td.usage = MTLTextureUsageShaderRead | MTLTextureUsageRenderTarget;
    td.storageMode = MTLStorageModePrivate;
    id<MTLTexture> made = [g_device newTextureWithDescriptor:td];
    if (!made)
        return out;
    objc_setAssociatedObject(aInterpolator, &kFiZeroKey, made, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    [made release];
    out.texture = made;
    out.needsClear = true;
    return out;
}

// Clears aZero to zero motion with a tiny render pass on the game's command buffer,
// before the interpolator encode uses it.
void ClearZeroMotionTexture(id aCommandBuffer, id<MTLTexture> aZero)
{
    if (!aZero || !aCommandBuffer)
        return;
    InternalGuard guard;
    MTLRenderPassDescriptor* rp = [MTLRenderPassDescriptor renderPassDescriptor];
    rp.colorAttachments[0].texture = aZero;
    rp.colorAttachments[0].loadAction = MTLLoadActionClear;
    rp.colorAttachments[0].clearColor = MTLClearColorMake(0, 0, 0, 0);
    rp.colorAttachments[0].storeAction = MTLStoreActionStore;
    id<MTLRenderCommandEncoder> encoder =
        [(id<MTLCommandBuffer>)aCommandBuffer renderCommandEncoderWithDescriptor:rp];
    [encoder endEncoding];
}

void LogInterpolatorDescriptor(id aDesc, id aResult)
{
    if (@available(macOS 26.0, *))
    {
    MTLFXFrameInterpolatorDescriptor* d = (MTLFXFrameInterpolatorDescriptor*)aDesc;
    Log("fg interpolator created: class=%s scaler=%s input=%lux%lu output=%lux%lu color=%s output=%s depth=%s "
        "motion=%s ui=%s",
        aResult ? class_getName(object_getClass(aResult)) : "nil", d.scaler ? "set" : "nil",
        static_cast<unsigned long>(d.inputWidth), static_cast<unsigned long>(d.inputHeight),
        static_cast<unsigned long>(d.outputWidth), static_cast<unsigned long>(d.outputHeight),
        FormatText(d.colorTextureFormat).c_str(), FormatText(d.outputTextureFormat).c_str(),
        FormatText(d.depthTextureFormat).c_str(), FormatText(d.motionTextureFormat).c_str(),
        FormatText(d.uiTextureFormat).c_str());
    }
}

void H_fiEncode(id self, SEL sel, id commandBuffer);

void HookInterpolatorInstance(id aInterpolator)
{
    if (!aInterpolator)
        return;
    objc_setAssociatedObject(aInterpolator, &kFiLogCountKey, [NSNumber numberWithInt:0],
                             OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    Hook(object_getClass(aInterpolator), @selector(encodeToCommandBuffer:), (IMP)H_fiEncode, o_fiEncode, true);
}

id H_fiNew(id self, SEL sel, id device)
{
    id result = nil;
    if (t_internal)
        result = ORIG(o_fiNew, id (*)(id, SEL, id), self)(self, sel, device);
    else
        result = CreateInterpolator(self, [&](id aDesc) {
            return ORIG(o_fiNew, id (*)(id, SEL, id), aDesc)(aDesc, sel, device);
        });
    if (!t_internal)
    {
        try
        {
            LogInterpolatorDescriptor(self, result);
            HookInterpolatorInstance(result);
        }
        catch (...)
        {
        }
    }
    return result;
}

id H_fiNewCompiler(id self, SEL sel, id device, id compiler)
{
    id result = nil;
    if (t_internal)
        result = ORIG(o_fiNewCompiler, id (*)(id, SEL, id, id), self)(self, sel, device, compiler);
    else
        result = CreateInterpolator(self, [&](id aDesc) {
            return ORIG(o_fiNewCompiler, id (*)(id, SEL, id, id), aDesc)(aDesc, sel, device, compiler);
        });
    if (!t_internal)
    {
        try
        {
            Log("fg interpolator created through the Metal 4 factory (newFrameInterpolatorWithDevice:compiler:)");
            LogInterpolatorDescriptor(self, result);
            HookInterpolatorInstance(result);
        }
        catch (...)
        {
        }
    }
    return result;
}

void H_fiEncode(id self, SEL sel, id commandBuffer)
{
    if (!t_internal)
    {
        // Per-interpolator cap: the first 3 encodes of each interpolator log its inputs.
        const int logs = [(NSNumber*)objc_getAssociatedObject(self, &kFiLogCountKey) intValue];
        if (logs < 3)
        {
            objc_setAssociatedObject(self, &kFiLogCountKey, [NSNumber numberWithInt:logs + 1],
                                     OBJC_ASSOCIATION_RETAIN_NONATOMIC);
            try
            {
                if (@available(macOS 26.0, *))
                {
                    id<MTLFXFrameInterpolator> fi = (id<MTLFXFrameInterpolator>)self;
                    Log("fg interpolator encode: color=%s prevColor=%s depth=%s motion=%s output=%s ui=%s "
                        "uiComposited=%s reset=%s depthReversed=%s dt=%.4f fov=%.3f aspect=%.4f near=%.4f far=%.1f "
                        "jitter=(%.3f,%.3f) mvScale=(%.3f,%.3f)",
                        TextureSummary(fi.colorTexture).c_str(), TextureSummary(fi.prevColorTexture).c_str(),
                        TextureSummary(fi.depthTexture).c_str(), TextureSummary(fi.motionTexture).c_str(),
                        TextureSummary(fi.outputTexture).c_str(), TextureSummary(fi.uiTexture).c_str(),
                        fi.isUITextureComposited ? "YES" : "NO", fi.shouldResetHistory ? "YES" : "NO",
                        fi.isDepthReversed ? "YES" : "NO", fi.deltaTime, fi.fieldOfView, fi.aspectRatio,
                        fi.nearPlane, fi.farPlane, fi.jitterOffsetX, fi.jitterOffsetY, fi.motionVectorScaleX,
                        fi.motionVectorScaleY);
                }
            }
            catch (...)
            {
            }
        }
    }
    // v0.4 motion experiment: only interpolators this plugin created with a motion format.
    id scaler = t_internal ? nil : objc_getAssociatedObject(self, &kFiScalerKey);
    if (!scaler)
    {
        ORIG(o_fiEncode, void (*)(id, SEL, id), self)(self, sel, commandBuffer);
        return;
    }
    if (@available(macOS 26.0, *))
    {
        id<MTLFXFrameInterpolator> fi = (id<MTLFXFrameInterpolator>)self;
        id<MTLFXTemporalScaler> ts = (id<MTLFXTemporalScaler>)scaler;
        const MTLPixelFormat format =
            static_cast<MTLPixelFormat>([(NSNumber*)objc_getAssociatedObject(self, &kFiMotionFmtKey) integerValue]);
        id<MTLTexture> gameMotion = [fi.motionTexture retain];
        const float gameScaleX = fi.motionVectorScaleX;
        const float gameScaleY = fi.motionVectorScaleY;
        try
        {
            id<MTLTexture> motion = ts.motionTexture;
            const bool usable = motion && motion.pixelFormat == format;
            if (usable)
            {
                fi.motionTexture = motion;
                fi.motionVectorScaleX = ts.motionVectorScaleX;
                fi.motionVectorScaleY = ts.motionVectorScaleY;
                g_motionSubstituted.fetch_add(1, std::memory_order_relaxed);
            }
            else
            {
                // Never hand MetalFX a texture in a format the interpolator was not made for.
                // The zero-motion texture is cleared on the game's command buffer, before
                // the interpolator encode, so nothing waits on the encode thread.
                ZeroMotionTexture zero =
                    EnsureZeroMotionTexture(self, fi.depthTexture ? fi.depthTexture : motion, format);
                if (zero.texture && zero.needsClear)
                    ClearZeroMotionTexture(commandBuffer, zero.texture);
                fi.motionTexture = zero.texture;
                g_motionFallback.fetch_add(1, std::memory_order_relaxed);
            }
            if (g_motionLogs.fetch_add(1, std::memory_order_relaxed) < 3)
                Log("fg motion fix: encode with %s motion %s scale=(%.3f,%.3f) (game passed %s scale=(%.3f,%.3f))",
                    usable ? "upscaler" : "zero-fallback", TextureSummary(fi.motionTexture).c_str(),
                    fi.motionVectorScaleX, fi.motionVectorScaleY, TextureSummary(gameMotion).c_str(), gameScaleX,
                    gameScaleY);
            ORIG(o_fiEncode, void (*)(id, SEL, id), self)(self, sel, commandBuffer);
        }
        catch (...)
        {
            // Restore the game's values on every path before propagating.
            fi.motionTexture = gameMotion;
            fi.motionVectorScaleX = gameScaleX;
            fi.motionVectorScaleY = gameScaleY;
            [gameMotion release];
            throw;
        }
        // Leave the interpolator as the game set it.
        fi.motionTexture = gameMotion;
        fi.motionVectorScaleX = gameScaleX;
        fi.motionVectorScaleY = gameScaleY;
        [gameMotion release];
        return;
    }
    ORIG(o_fiEncode, void (*)(id, SEL, id), self)(self, sel, commandBuffer);
}

void MotionFixCountersImpl(uint64_t& aPatched, uint64_t& aSubstituted, uint64_t& aFallback)
{
    aPatched = g_motionPatched.load(std::memory_order_relaxed);
    aSubstituted = g_motionSubstituted.load(std::memory_order_relaxed);
    aFallback = g_motionFallback.load(std::memory_order_relaxed);
}

bool InstallCheapHooks()
{
    std::lock_guard<std::mutex> life(g_lifecycleMutex);
    if (g_cheapHooksInstalled)
        return true;
    if (!DiscoverClasses())
        return false;

    bool stageBoundary = false;
    @autoreleasepool
    {
        InternalGuard guard;
        if ([g_device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary])
        {
            for (id<MTLCounterSet> set in g_device.counterSets)
            {
                if ([set.name isEqualToString:MTLCommonCounterSetTimestamp])
                {
                    g_timestampSet = [set retain];
                    stageBoundary = true;
                    break;
                }
            }
        }
    }
    ProfileSetMetalDevice((void*)g_device, (void*)g_timestampSet, stageBoundary);
    Log("counter sampling: %s", stageBoundary ? "stage-boundary supported"
                                              : "unsupported, profiles fall back to cb-only times");

    int ok = 0;
    int total = 0;
    auto H = [&](Class aClass, SEL aSel, IMP aImp, Orig& aOrig) {
        ++total;
        if (Hook(aClass, aSel, aImp, aOrig, true))
            ++ok;
    };

    Class cb = g_classes.commandBuffer;
    H(cb, @selector(commit), (IMP)H_cbCommit, o_cbCommit);
    H(cb, @selector(presentDrawable:), (IMP)H_cbPresent, o_cbPresent);
    H(cb, @selector(presentDrawable:atTime:), (IMP)H_cbPresentAt, o_cbPresentAt);
    H(cb, @selector(presentDrawable:afterMinimumDuration:), (IMP)H_cbPresentAfter, o_cbPresentAfter);

    Class drawable = objc_getClass("CAMetalDrawable");
    if (drawable)
    {
        H(drawable, @selector(present), (IMP)H_drPresent, o_drPresent);
        H(drawable, @selector(presentAtTime:), (IMP)H_drPresentAt, o_drPresentAt);
        H(drawable, @selector(presentAfterMinimumDuration:), (IMP)H_drPresentAfter, o_drPresentAfter);
    }
    else
    {
        LogMissingOnce("cheap", nil, @selector(present));
    }

    // Pipeline naming on the concrete device class (see "Pipeline naming" above).
    Class device = g_device ? object_getClass(g_device) : nil;
    int named = 0;
    int namedTotal = 0;
    auto N = [&](SEL aSel, IMP aImp, Orig& aOrig) {
        ++namedTotal;
        if (Hook(device, aSel, aImp, aOrig, true))
            ++named;
    };
    N(@selector(newRenderPipelineStateWithDescriptor:error:), (IMP)H_newRps, o_newRps);
    N(@selector(newRenderPipelineStateWithDescriptor:options:reflection:error:), (IMP)H_newRpsRefl, o_newRpsRefl);
    N(@selector(newRenderPipelineStateWithDescriptor:completionHandler:), (IMP)H_newRpsAsync, o_newRpsAsync);
    N(@selector(newRenderPipelineStateWithDescriptor:options:completionHandler:), (IMP)H_newRpsReflAsync,
      o_newRpsReflAsync);
    N(@selector(newComputePipelineStateWithFunction:error:), (IMP)H_newCpsFn, o_newCpsFn);
    N(@selector(newComputePipelineStateWithFunction:options:reflection:error:), (IMP)H_newCpsFnRefl, o_newCpsFnRefl);
    N(@selector(newComputePipelineStateWithFunction:completionHandler:), (IMP)H_newCpsFnAsync, o_newCpsFnAsync);
    N(@selector(newComputePipelineStateWithFunction:options:completionHandler:), (IMP)H_newCpsFnReflAsync,
      o_newCpsFnReflAsync);
    N(@selector(newComputePipelineStateWithDescriptor:options:reflection:error:), (IMP)H_newCpsDescRefl,
      o_newCpsDescRefl);
    N(@selector(newComputePipelineStateWithDescriptor:options:completionHandler:), (IMP)H_newCpsDescReflAsync,
      o_newCpsDescReflAsync);

    // MetalFX frame interpolator observation (logs only).
    Class fiDesc = objc_getClass("MTLFXFrameInterpolatorDescriptor");
    int fiOk = 0;
    if (fiDesc)
    {
        fiOk += Hook(fiDesc, @selector(newFrameInterpolatorWithDevice:), (IMP)H_fiNew, o_fiNew, true) ? 1 : 0;
        fiOk += Hook(fiDesc, @selector(newFrameInterpolatorWithDevice:compiler:), (IMP)H_fiNewCompiler,
                     o_fiNewCompiler, true)
                    ? 1
                    : 0;
    }
    Log("fg interpolator observation: %d/2 factory hooks (descriptor class %s)", fiOk,
        fiDesc ? class_getName(fiDesc) : "missing");

    g_cheapHooksInstalled = true;
    Log("cheap hooks installed: %d/%d (command buffer class %s); pipeline naming %d/%d (device class %s)", ok,
        total, cb ? class_getName(cb) : "nil", named, namedTotal, device ? class_getName(device) : "nil");
    return ok > 0;
}

void UninstallCheapHooks()
{
    {
        std::lock_guard<std::mutex> life(g_lifecycleMutex);
        if (!g_cheapHooksInstalled)
            return;
        {
            std::lock_guard<std::mutex> hookLock(g_hookMutex);
            RestoreListLocked(g_profInstalled);
            RestoreListLocked(g_cheapInstalled);
        }
        g_profHooksInstalled = false;
        g_cheapHooksInstalled = false;
    }
    Log("hooks removed (cheap and profiling); nothing attached");
}

bool InstallProfilingHooks()
{
    std::lock_guard<std::mutex> life(g_lifecycleMutex);
    if (g_profHooksInstalled)
        return true;
    if (!g_cheapHooksInstalled || !g_classes.commandBuffer)
        return false;

    int ok = 0;
    int total = 0;
    auto H = [&](Class aClass, SEL aSel, IMP aImp, Orig& aOrig) {
        ++total;
        if (Hook(aClass, aSel, aImp, aOrig, false))
            ++ok;
    };

    Class cb = g_classes.commandBuffer;
    H(cb, @selector(renderCommandEncoderWithDescriptor:), (IMP)H_cbRender, o_cbRender);
    H(cb, @selector(parallelRenderCommandEncoderWithDescriptor:), (IMP)H_cbParallel, o_cbParallel);
    H(cb, @selector(computeCommandEncoder), (IMP)H_cbCompute, o_cbCompute);
    H(cb, @selector(computeCommandEncoderWithDispatchType:), (IMP)H_cbComputeType, o_cbComputeType);
    H(cb, @selector(computeCommandEncoderWithDescriptor:), (IMP)H_cbComputeDesc, o_cbComputeDesc);
    H(cb, @selector(blitCommandEncoder), (IMP)H_cbBlit, o_cbBlit);
    H(cb, @selector(blitCommandEncoderWithDescriptor:), (IMP)H_cbBlitDesc, o_cbBlitDesc);
    H(cb, @selector(accelerationStructureCommandEncoder), (IMP)H_cbAccel, o_cbAccel);
    H(cb, @selector(accelerationStructureCommandEncoderWithDescriptor:), (IMP)H_cbAccelDesc, o_cbAccelDesc);
    H(cb, @selector(resourceStateCommandEncoder), (IMP)H_cbResState, o_cbResState);
    H(cb, @selector(resourceStateCommandEncoderWithDescriptor:), (IMP)H_cbResStateDesc, o_cbResStateDesc);

    if (g_classes.parallel)
        H(g_classes.parallel, @selector(renderCommandEncoder), (IMP)H_parSub, o_parSub);

    HookRenderEncoderClass(g_classes.render, ok, total);
    if (g_classes.renderFromParallel && g_classes.renderFromParallel != g_classes.render)
        HookRenderEncoderClass(g_classes.renderFromParallel, ok, total);

    HookComputeEncoderClass(g_classes.compute, ok, total);
    if (g_classes.computeConcurrent && g_classes.computeConcurrent != g_classes.compute)
        HookComputeEncoderClass(g_classes.computeConcurrent, ok, total);

    ScanOtherEncoderSelectors();

    // Any profiling selectors found missing are logged once by Hook(); the capture
    // still records whatever the present classes support.
    g_profHooksInstalled = true;
    Log("profiling hooks installed: %d/%d", ok, total);
    return true;
}

void UninstallProfilingHooks()
{
    std::lock_guard<std::mutex> life(g_lifecycleMutex);
    if (!g_profHooksInstalled)
        return;
    {
        std::lock_guard<std::mutex> hookLock(g_hookMutex);
        RestoreListLocked(g_profInstalled);
    }
    g_profHooksInstalled = false;
    Log("profiling hooks removed: back to the cheap path");
}

void MotionFixCounters(uint64_t& aPatchedInterpolators, uint64_t& aSubstituted, uint64_t& aFallback)
{
    MotionFixCountersImpl(aPatchedInterpolators, aSubstituted, aFallback);
}


} // namespace mwobs
