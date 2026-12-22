// Multithreaded stress for macwall_observer's capture path: 8 encoding threads + a presenting
// main thread, capture armed through profile.request like in the game.
#import <Metal/Metal.h>
#import <QuartzCore/QuartzCore.h>
#include <atomic>
#include <cstdio>
#include <string>
#include <thread>
#include <vector>
#include <unistd.h>

#include "../src/Perf.hpp"
namespace mwobs {
bool InstallCheapHooks();
void ControlStart();
void ControlStop();
}

static const char* kSrc = R"(
#include <metal_stdlib>
using namespace metal;
vertex float4 vs(uint vid [[vertex_id]], const device float4* v [[buffer(0)]]) { return v[vid % 3]; }
fragment float4 fs() { return float4(1,0,0,1); }
kernel void k(device float* b [[buffer(0)]], uint i [[thread_position_in_grid]]) { b[i] = b[i] * 0.5f + 1.0f; }
)";

int main(int argc, char** argv)
{
    @autoreleasepool {
    const std::string dir = argc > 1 ? argv[1] : "/tmp";
    const int seconds = argc > 2 ? atoi(argv[2]) : 12;
    id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
    mwobs::SetPluginDir(dir);

    if (!mwobs::InstallCheapHooks()) { fprintf(stderr, "cheap hooks failed\n"); return 2; }
    mwobs::ControlStart();

    NSError* err = nil;
    id<MTLLibrary> lib = [dev newLibraryWithSource:@(kSrc) options:nil error:&err];
    MTLRenderPipelineDescriptor* rpd = [MTLRenderPipelineDescriptor new];
    rpd.vertexFunction = [lib newFunctionWithName:@"vs"];
    rpd.fragmentFunction = [lib newFunctionWithName:@"fs"];
    rpd.colorAttachments[0].pixelFormat = MTLPixelFormatBGRA8Unorm;
    rpd.depthAttachmentPixelFormat = MTLPixelFormatDepth32Float;
    rpd.label = @"stress-rps";
    id<MTLRenderPipelineState> rps = [dev newRenderPipelineStateWithDescriptor:rpd error:&err];
    id<MTLComputePipelineState> cps = [dev newComputePipelineStateWithFunction:[lib newFunctionWithName:@"k"] error:&err];
    if (!rps || !cps) { fprintf(stderr, "pipeline: %s\n", err.localizedDescription.UTF8String); return 2; }
    // An unlabelled pipeline from the asynchronous factory exercises the plugin's
    // wrapped completion handler (pipeline naming).
    rpd.label = @"";
    __block id<MTLRenderPipelineState> rpsAsync = nil;
    dispatch_semaphore_t made = dispatch_semaphore_create(0);
    [dev newRenderPipelineStateWithDescriptor:rpd completionHandler:^(id<MTLRenderPipelineState> p, NSError* e) {
        rpsAsync = p;
        dispatch_semaphore_signal(made);
    }];
    dispatch_semaphore_wait(made, DISPATCH_TIME_FOREVER);
    if (!rpsAsync) { fprintf(stderr, "async pipeline failed\n"); return 2; }
    id<MTLRenderPipelineState> rpsAlt = rpsAsync; // plain copy: lambdas cannot capture __block

    id<MTLCommandQueue> q = [dev newCommandQueue];
    id<MTLBuffer> vbuf = [dev newBufferWithLength:4096 options:MTLResourceStorageModeShared];
    id<MTLBuffer> ibuf = [dev newBufferWithLength:4096 options:MTLResourceStorageModeShared];
    id<MTLBuffer> cbuf = [dev newBufferWithLength:1 << 20 options:MTLResourceStorageModePrivate];
    MTLTextureDescriptor* td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm width:512 height:512 mipmapped:NO];
    td.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead; td.storageMode = MTLStorageModePrivate;
    MTLTextureDescriptor* dd = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatDepth32Float width:512 height:512 mipmapped:NO];
    dd.usage = MTLTextureUsageRenderTarget; dd.storageMode = MTLStorageModePrivate;

    CAMetalLayer* layer = [CAMetalLayer layer];
    layer.device = dev; layer.pixelFormat = MTLPixelFormatBGRA8Unorm; layer.drawableSize = CGSizeMake(256, 256);

    std::atomic<bool> stop{false};
    std::atomic<long> encoded{0};
    std::vector<std::thread> workers;
    for (int w = 0; w < 8; ++w) {
        workers.emplace_back([&, w] {
            id<MTLTexture> color = [dev newTextureWithDescriptor:td];
            id<MTLTexture> depth = [dev newTextureWithDescriptor:dd];
            while (!stop.load()) {
                @autoreleasepool {
                    id<MTLCommandBuffer> cb = [q commandBuffer];
                    for (int pass = 0; pass < 6; ++pass) {
                        MTLRenderPassDescriptor* rp = [MTLRenderPassDescriptor renderPassDescriptor];
                        rp.colorAttachments[0].texture = color;
                        rp.colorAttachments[0].loadAction = MTLLoadActionClear;
                        rp.colorAttachments[0].storeAction = MTLStoreActionStore;
                        rp.depthAttachment.texture = depth;
                        rp.depthAttachment.loadAction = MTLLoadActionClear;
                        rp.depthAttachment.storeAction = MTLStoreActionDontCare;
                        id<MTLRenderCommandEncoder> re = [cb renderCommandEncoderWithDescriptor:rp];
                        [re setRenderPipelineState:(pass & 1) ? rps : rpsAlt];
                        [re setVertexBuffer:vbuf offset:0 atIndex:0];
                        for (int d = 0; d < 40; ++d) {
                            [re drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
                            [re drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:3 indexType:MTLIndexTypeUInt16
                                          indexBuffer:ibuf indexBufferOffset:0 instanceCount:1 baseVertex:0 baseInstance:0];
                            [re drawIndexedPrimitives:MTLPrimitiveTypeTriangle indexCount:3 indexType:MTLIndexTypeUInt16
                                          indexBuffer:ibuf indexBufferOffset:0 instanceCount:2];
                        }
                        [re endEncoding];
                        id<MTLComputeCommandEncoder> ce = (pass & 1) ? [cb computeCommandEncoder]
                                                                    : [cb computeCommandEncoderWithDispatchType:MTLDispatchTypeConcurrent];
                        [ce setComputePipelineState:cps];
                        [ce setBuffer:cbuf offset:0 atIndex:0];
                        for (int d = 0; d < 20; ++d)
                            [ce dispatchThreadgroups:MTLSizeMake(64,1,1) threadsPerThreadgroup:MTLSizeMake(64,1,1)];
                        [ce endEncoding];
                        id<MTLBlitCommandEncoder> be = [cb blitCommandEncoder];
                        [be fillBuffer:cbuf range:NSMakeRange(0, 4096) value:0];
                        [be endEncoding];
                        encoded.fetch_add(3);
                    }
                    [cb commit];
                }
            }
        });
    }
    const double start = CACurrentMediaTime();
    bool requested = false;
    long frames = 0;
    while (CACurrentMediaTime() - start < seconds) {
        @autoreleasepool {
            if (!requested && CACurrentMediaTime() - start > 2.0) {
                FILE* f = fopen((dir + "/profile.request").c_str(), "w"); if (f) fclose(f);
                requested = true;
            }
            id<CAMetalDrawable> drawable = [layer nextDrawable];
            id<MTLCommandBuffer> cb = [q commandBuffer];
            if (drawable) {
                MTLRenderPassDescriptor* rp = [MTLRenderPassDescriptor renderPassDescriptor];
                rp.colorAttachments[0].texture = drawable.texture;
                rp.colorAttachments[0].loadAction = MTLLoadActionClear;
                rp.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> re = [cb renderCommandEncoderWithDescriptor:rp];
                [re endEncoding];
                [cb presentDrawable:drawable];
            }
            [cb commit];
            ++frames;
            usleep(8000);
        }
    }
    stop = true;
    for (auto& t : workers) t.join();
    sleep(3); // let the control thread write the profile
    mwobs::ControlStop();
    printf("stress done: %ld frames, %ld encoders\n", frames, encoded.load());
    }
    return 0;
}
