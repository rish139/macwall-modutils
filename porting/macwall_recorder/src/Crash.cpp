// Writes the crash to the session file, then lets the handler that was there before (Codeware's) finish the job.
#include "Recorder.hpp"

#include <pthread.h>
#include <mach/mach.h>
#include <signal.h>
#include <sys/ucontext.h>
#include <unistd.h>

namespace rec
{
namespace
{
constexpr int kSignals[] = {SIGSEGV, SIGBUS, SIGILL, SIGTRAP, SIGABRT, SIGFPE};
struct sigaction g_previous[NSIG];
std::atomic<bool> g_entered{false};

void Report(int aSignal, const siginfo_t* aInfo, const ucontext_t* aContext)
{
    const auto& state = aContext->uc_mcontext->__ss;
    const uintptr_t pc = Strip(arm_thread_state64_get_pc(state));
    const uintptr_t lr = Strip(arm_thread_state64_get_lr(state));
    uint64_t tid = 0;
    pthread_threadid_np(nullptr, &tid);
    Text().Add("crash signal=").Dec(aSignal).Add(" code=").Dec(aInfo ? aInfo->si_code : 0).Add(" addr=")
        .Hex(aInfo ? reinterpret_cast<uintptr_t>(aInfo->si_addr) : 0).Add(" tid=").Dec(static_cast<int64_t>(tid))
        .Add(pthread_main_np() ? " thread=main" : " thread=worker").Write();
    Text().Add("frame #0 ").Where(pc).Write();
    Text().Add("frame #1 ").Where(lr).Write();
    uintptr_t frames[48];
    const size_t count = Walk(arm_thread_state64_get_fp(state), frames, 48);
    int index = 2;
    for (size_t i = 0; i < count; ++i)
    {
        if (i == 0 && frames[0] == lr)
            continue; // lr is already frame #1
        Text().Add("frame #").Dec(index++).Add(" ").Where(frames[i]).Write();
    }
    for (int row = 0; row < 29; row += 4)
    {
        Text text;
        text.Add("regs");
        for (int i = row; i < row + 4 && i < 29; ++i)
            text.Add(" x").Dec(i).Add("=").Hex(state.__x[i]);
        text.Write();
    }
    WriteRecentResources();
    Text().Add("crash end").Write();
    fsync(SessionFd());
}

void Handler(int aSignal, siginfo_t* aInfo, void* aContext)
{
    if (!g_entered.exchange(true) && SessionFd() >= 0 && aContext)
        Report(aSignal, aInfo, static_cast<const ucontext_t*>(aContext));
    else if (aContext)
    {
        // A second fault, or we were called through our own chain: stop here.
        signal(aSignal, SIG_DFL);
        return;
    }
    const struct sigaction& previous = g_previous[aSignal];
    if (previous.sa_flags & SA_SIGINFO)
        previous.sa_sigaction(aSignal, aInfo, aContext);
    else if (previous.sa_handler != SIG_DFL && previous.sa_handler != SIG_IGN)
        previous.sa_handler(aSignal);
    else
        signal(aSignal, SIG_DFL); // returning runs the faulting instruction again, now with the default action
}
} // namespace

void HoldCrashHandlers()
{
    for (const int number : kSignals)
    {
        struct sigaction current{};
        if (sigaction(number, nullptr, &current) != 0 ||
            ((current.sa_flags & SA_SIGINFO) && current.sa_sigaction == &Handler))
            continue;
        g_previous[number] = current;
        struct sigaction ours{};
        ours.sa_sigaction = &Handler;
        ours.sa_flags = SA_SIGINFO | SA_ONSTACK;
        sigemptyset(&ours.sa_mask);
        sigaction(number, &ours, nullptr);
    }
}
} // namespace rec
