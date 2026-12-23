// Notices when the game stops producing frames and writes down what every thread was doing.
#include "Recorder.hpp"

#include <mach/mach.h>
#include <pthread.h>

#include <chrono>
#include <cstring>
#include <thread>

namespace rec
{
namespace
{
std::atomic<int64_t> g_beat{0};
std::atomic<uint64_t> g_frames{0};
std::atomic<bool> g_running{false};

void WriteThreads()
{
    thread_act_array_t threads = nullptr;
    mach_msg_type_number_t count = 0;
    if (task_threads(mach_task_self(), &threads, &count) != KERN_SUCCESS)
        return;
    const thread_t self = mach_thread_self();
    for (mach_msg_type_number_t i = 0; i < count; ++i)
    {
        if (threads[i] != self && i < 256)
        {
            char name[64] = "";
            if (pthread_t thread = pthread_from_mach_thread_np(threads[i]))
                pthread_getname_np(thread, name, sizeof(name));
            // Between suspend and resume: kernel calls only. A lock held by the stopped thread must not matter.
            uintptr_t frames[25];
            size_t depth = 0;
            if (thread_suspend(threads[i]) != KERN_SUCCESS)
                continue;
            arm_thread_state64_t state;
            mach_msg_type_number_t size = ARM_THREAD_STATE64_COUNT;
            if (thread_get_state(threads[i], ARM_THREAD_STATE64, reinterpret_cast<thread_state_t>(&state), &size) ==
                KERN_SUCCESS)
            {
                frames[depth++] = Strip(arm_thread_state64_get_pc(state));
                depth += Walk(arm_thread_state64_get_fp(state), frames + 1, i == 0 ? 24 : 9);
            }
            thread_resume(threads[i]);
            Text text;
            text.Add("thread ").Dec(i).Add(" \"").Add(name[0] ? name : (i == 0 ? "main" : "?")).Add("\"");
            for (size_t f = 0; f < depth; ++f)
                text.Add(" ").Where(frames[f]);
            text.Write();
        }
    }
    for (mach_msg_type_number_t i = 0; i < count; ++i)
        mach_port_deallocate(mach_task_self(), threads[i]);
    vm_deallocate(mach_task_self(), reinterpret_cast<vm_address_t>(threads), count * sizeof(thread_t));
    mach_port_deallocate(mach_task_self(), self);
}

void Watch(int aFreezeMs)
{
    pthread_setname_np("macwall-recorder");
    const bool freezes = !Off("FREEZE"), crashes = !Off("CRASH");
    int64_t last = NowMs(), frozenSince = 0;
    int reports = 0;
    const int step = aFreezeMs < 2000 ? 50 : 500;
    for (;;)
    {
        std::this_thread::sleep_for(std::chrono::milliseconds(step));
        const int64_t now = NowMs();
        if (crashes)
            HoldCrashHandlers();
        if (now - last > step + 2000)
            g_beat = now; // we were stopped as well: the Mac slept or the process was paused
        last = now;
        const int64_t beat = g_beat.load();
        const int64_t silent = beat && g_running && freezes ? now - beat : 0;
        if (frozenSince && beat > frozenSince)
        {
            Line("freeze over after %lld ms", static_cast<long long>(beat - frozenSince));
            frozenSince = 0;
            reports = 0;
        }
        // Once when it is first noticed and once more later: two pictures show whether anything moves.
        if ((silent > aFreezeMs && reports == 0) || (silent > aFreezeMs * 3 && reports == 1))
        {
            frozenSince = beat;
            ++reports;
            Line("freeze no_frame_for_ms=%lld frames_so_far=%llu picture=%d", static_cast<long long>(silent),
                 static_cast<unsigned long long>(g_frames.load()), reports);
            WriteThreads();
            WriteRecentResources();
            Line("freeze end");
        }
    }
}
} // namespace

void Beat()
{
    g_beat.store(NowMs(), std::memory_order_relaxed);
    g_frames.fetch_add(1, std::memory_order_relaxed);
}

void SetRunning(bool aRunning)
{
    g_beat = aRunning ? NowMs() : 0;
    g_running = aRunning;
}

void StartWatch(int aFreezeMs) { std::thread(&Watch, aFreezeMs).detach(); }
} // namespace rec
