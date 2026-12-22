// Frame-generation harness for macwall_observer: reproduces Cyberpunk 2077 2.5.0's MetalFX setup
// on this Mac, as the plugin logged it in game:
//   temporal upscaler 1119x699 -> 2238x1398 attached to the interpolator (scaler=set);
//   interpolator descriptor with NO motion format, colour RGBA8Unorm_sRGB 2238x1398,
//   depth Depth32Float_Stencil8 1119x699, and the depth texture bound as "motion";
//   mvScale (1119, 699), reversed depth.
// It runs ~6 s of frames, arms a capture through profile.request after 3 s, and prints
// the plugin's motion-experiment counters. Run once with MWOBS_FG_MOTION=0 and once with 1 and
// compare the profiles (tools/perf_passes.py): with the experiment the interpolator gets the
// upscaler's motion vectors, but its optical-flow chain (computeLuminance ...) stays and costs
// the same GPU time, so the option saves nothing.
#import <Metal/Metal.h>
#import <MetalFX/MetalFX.h>
#import <QuartzCore/QuartzCore.h>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <unistd.h>

#include "../src/Perf.hpp"
namespace mwobs {
bool InstallCheapHooks();
void ControlStart();
void ControlStop();
}

static id<MTLTexture> MakeTexture(id<MTLDevice> dev, MTLPixelFormat fmt, NSUInteger w, NSUInteger h, MTLTextureUsage usage)
{
    MTLTextureDescriptor* td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:fmt width:w height:h mipmapped:NO];
    td.usage = usage | MTLTextureUsageShaderRead;
    td.storageMode = MTLStorageModePrivate;
    return [dev newTextureWithDescriptor:td];
}

int main(int argc, char** argv)
{
    @autoreleasepool {
    if (@available(macOS 26.0, *)) {
    const std::string dir = argc > 1 ? argv[1] : "/tmp";
    const double seconds = argc > 2 ? atof(argv[2]) : 6.0;
    const char* motionEnv = getenv("MWOBS_FG_MOTION");
    id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
    mwobs::SetPluginDir(dir);
    mwobs::Config config;
    config.fgMotionFromScaler = motionEnv && atoi(motionEnv) == 1;
    mwobs::SetConfig(config);
    if (!mwobs::InstallCheapHooks()) { fprintf(stderr, "hooks failed\n"); return 2; }
    mwobs::ControlStart();

    const NSUInteger iw = 1119, ih = 699, ow = 2238, oh = 1398;
    MTLFXTemporalScalerDescriptor* sd = [MTLFXTemporalScalerDescriptor new];
    sd.colorTextureFormat = MTLPixelFormatRGBA16Float;
    sd.depthTextureFormat = MTLPixelFormatDepth32Float_Stencil8;
    sd.motionTextureFormat = MTLPixelFormatRG16Float;
    sd.outputTextureFormat = MTLPixelFormatRGBA16Float;
    sd.inputWidth = iw; sd.inputHeight = ih; sd.outputWidth = ow; sd.outputHeight = oh;
    id<MTLFXTemporalScaler> scaler = [sd newTemporalScalerWithDevice:dev];
    if (!scaler) { fprintf(stderr, "temporal scaler creation failed\n"); return 2; }

    MTLFXFrameInterpolatorDescriptor* fd = [MTLFXFrameInterpolatorDescriptor new];
    fd.colorTextureFormat = MTLPixelFormatRGBA8Unorm_sRGB;
    fd.outputTextureFormat = MTLPixelFormatRGBA8Unorm_sRGB;
    fd.depthTextureFormat = MTLPixelFormatDepth32Float_Stencil8;
    fd.motionTextureFormat = MTLPixelFormatInvalid; // as the game does
    fd.scaler = (id<MTLFXFrameInterpolatableScaler>)scaler;
    id<MTLFXFrameInterpolator> fi = [fd newFrameInterpolatorWithDevice:dev];
    if (!fi) {
        // The game passed 0x0 sizes; if MetalFX needs them here, give them and say so.
        fd.inputWidth = iw; fd.inputHeight = ih; fd.outputWidth = ow; fd.outputHeight = oh;
        fi = [fd newFrameInterpolatorWithDevice:dev];
        fprintf(stderr, "note: interpolator needed explicit sizes in this harness\n");
    }
    if (!fi) { fprintf(stderr, "frame interpolator creation failed\n"); return 2; }

    id<MTLTexture> sColor = MakeTexture(dev, MTLPixelFormatRGBA16Float, iw, ih, scaler.colorTextureUsage | MTLTextureUsageRenderTarget);
    id<MTLTexture> depth = MakeTexture(dev, MTLPixelFormatDepth32Float_Stencil8, iw, ih, scaler.depthTextureUsage | MTLTextureUsageRenderTarget);
    id<MTLTexture> motion = MakeTexture(dev, MTLPixelFormatRG16Float, iw, ih, scaler.motionTextureUsage | MTLTextureUsageRenderTarget);
    id<MTLTexture> sOut = MakeTexture(dev, MTLPixelFormatRGBA16Float, ow, oh, scaler.outputTextureUsage);
    id<MTLTexture> color[2] = {
        MakeTexture(dev, MTLPixelFormatRGBA8Unorm_sRGB, ow, oh, fi.colorTextureUsage | MTLTextureUsageRenderTarget),
        MakeTexture(dev, MTLPixelFormatRGBA8Unorm_sRGB, ow, oh, fi.colorTextureUsage | MTLTextureUsageRenderTarget)};
    id<MTLTexture> fOut = MakeTexture(dev, MTLPixelFormatRGBA8Unorm_sRGB, ow, oh, fi.outputTextureUsage);

    id<MTLCommandQueue> q = [dev newCommandQueue];
    CAMetalLayer* layer = [CAMetalLayer layer];
    layer.device = dev; layer.pixelFormat = MTLPixelFormatBGRA8Unorm; layer.drawableSize = CGSizeMake(256, 256);

    const double start = CACurrentMediaTime();
    bool requested = false;
    long frames = 0;
    while (CACurrentMediaTime() - start < seconds) {
        @autoreleasepool {
            if (!requested && CACurrentMediaTime() - start > 3.0) {
                FILE* f = fopen((dir + "/profile.request").c_str(), "w"); if (f) fclose(f);
                requested = true;
            }
            id<MTLCommandBuffer> cb = [q commandBuffer];
            // the "real frame": clear inputs so they hold defined data, then upscale
            MTLRenderPassDescriptor* rp = [MTLRenderPassDescriptor renderPassDescriptor];
            rp.colorAttachments[0].texture = sColor;
            rp.colorAttachments[0].loadAction = MTLLoadActionClear;
            rp.colorAttachments[0].clearColor = MTLClearColorMake(0.2 + 0.1 * (frames % 5), 0.3, 0.4, 1);
            rp.colorAttachments[0].storeAction = MTLStoreActionStore;
            rp.colorAttachments[1].texture = motion;
            rp.colorAttachments[1].loadAction = MTLLoadActionClear;
            rp.colorAttachments[1].clearColor = MTLClearColorMake(0.001, 0.0, 0, 0);
            rp.colorAttachments[1].storeAction = MTLStoreActionStore;
            rp.depthAttachment.texture = depth;
            rp.depthAttachment.loadAction = MTLLoadActionClear;
            rp.depthAttachment.storeAction = MTLStoreActionStore;
            rp.stencilAttachment.texture = depth;
            rp.stencilAttachment.loadAction = MTLLoadActionClear;
            rp.stencilAttachment.storeAction = MTLStoreActionStore;
            [[cb renderCommandEncoderWithDescriptor:rp] endEncoding];
            scaler.colorTexture = sColor; scaler.depthTexture = depth; scaler.motionTexture = motion;
            scaler.outputTexture = sOut;
            scaler.inputContentWidth = iw; scaler.inputContentHeight = ih;
            scaler.motionVectorScaleX = (float)iw; scaler.motionVectorScaleY = (float)ih;
            scaler.depthReversed = YES;
            scaler.reset = frames == 0;
            [scaler encodeToCommandBuffer:cb];
            // tonemapped output (stand-in: clear the current colour target)
            MTLRenderPassDescriptor* tp = [MTLRenderPassDescriptor renderPassDescriptor];
            tp.colorAttachments[0].texture = color[frames & 1];
            tp.colorAttachments[0].loadAction = MTLLoadActionClear;
            tp.colorAttachments[0].clearColor = MTLClearColorMake(0.1 * (frames % 7), 0.5, 0.5, 1);
            tp.colorAttachments[0].storeAction = MTLStoreActionStore;
            [[cb renderCommandEncoderWithDescriptor:tp] endEncoding];
            // the interpolator, driven exactly as the game drives it
            fi.colorTexture = color[frames & 1];
            fi.prevColorTexture = color[(frames + 1) & 1];
            fi.depthTexture = depth;
            fi.motionTexture = depth; // the game binds its depth texture here
            fi.outputTexture = fOut;
            fi.deltaTime = 1.0f / 60.0f; fi.fieldOfView = 60.0f; fi.aspectRatio = (float)ow / (float)oh;
            fi.nearPlane = 0.02f; fi.farPlane = 16000.0f;
            fi.motionVectorScaleX = (float)iw; fi.motionVectorScaleY = (float)ih;
            fi.depthReversed = YES;
            fi.shouldResetHistory = frames == 0;
            [fi encodeToCommandBuffer:cb];
            id<CAMetalDrawable> drawable = [layer nextDrawable];
            if (drawable) {
                MTLRenderPassDescriptor* pp = [MTLRenderPassDescriptor renderPassDescriptor];
                pp.colorAttachments[0].texture = drawable.texture;
                pp.colorAttachments[0].loadAction = MTLLoadActionClear;
                pp.colorAttachments[0].storeAction = MTLStoreActionStore;
                [[cb renderCommandEncoderWithDescriptor:pp] endEncoding];
                [cb presentDrawable:drawable];
            }
            [cb commit];
            ++frames;
        }
    }
    id<MTLCommandBuffer> fin = [q commandBuffer]; [fin commit]; [fin waitUntilCompleted];
    sleep(3); // let the capture finish and write
    mwobs::ControlStop();
    uint64_t patched = 0, substituted = 0, fallback = 0;
    mwobs::MotionFixCounters(patched, substituted, fallback);
    printf("fg harness done: frames=%ld fix=%d patched=%llu substituted=%llu fallback=%llu\n", frames,
           config.fgMotionFromScaler ? 1 : 0, (unsigned long long)patched, (unsigned long long)substituted,
           (unsigned long long)fallback);
    } else { fprintf(stderr, "needs macOS 26\n"); return 2; }
    }
    return 0;
}
