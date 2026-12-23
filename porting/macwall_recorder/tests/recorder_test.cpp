// Runs the crash and freeze paths for real, in child processes. No game needed.
#include "Recorder.hpp"

#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <mutex>
#include <thread>

namespace fs = std::filesystem;
namespace
{
int g_failures = 0;
fs::path g_root;

void Check(bool aOk, const char* aWhat)
{
    std::printf("%s %s\n", aOk ? "ok  " : "FAIL", aWhat);
    g_failures += !aOk;
}

struct Result
{
    int status;
    std::string log;
};

Result Child(const char* aName, const std::function<void()>& aBody)
{
    const fs::path folder = g_root / aName;
    std::fflush(stdout);
    const pid_t pid = fork();
    if (pid == 0)
    {
        rec::OpenSession(folder.string());
        rec::WatchImages();
        aBody();
        _exit(0);
    }
    int status = 0;
    waitpid(pid, &status, 0);
    std::string log;
    for (const auto& entry : fs::directory_iterator(folder))
    {
        std::ifstream file(entry.path());
        log.append(std::istreambuf_iterator<char>(file), {});
    }
    return {status, log};
}

bool Has(const std::string& aLog, const char* aText) { return aLog.find(aText) != std::string::npos; }

struct Thing
{
    char pad[0x150];
    int field;
};
[[gnu::noinline]] int ReadField(volatile Thing* aThing) { return aThing->field; }
[[gnu::noinline]] int Outer(volatile Thing* aThing) { return ReadField(aThing) + 1; }

void Previous(int aSignal, siginfo_t*, void*) // stands in for Codeware's handler
{
    _exit(100 + aSignal);
}
void InstallPrevious(int aSignal)
{
    struct sigaction action{};
    action.sa_sigaction = &Previous;
    action.sa_flags = SA_SIGINFO;
    sigaction(aSignal, &action, nullptr);
}
} // namespace

int main()
{
    g_root = fs::temp_directory_path() / ("recorder-test-" + std::to_string(getpid()));
    using rec::Verdict;
    const auto exists = [](uint64_t aPath) { return aPath == 7; };
    Check(rec::Judge(0, 5, exists) == Verdict::Fine, "no mesh is fine");
    Check(rec::Judge(7, 5, exists) == Verdict::Fine, "existing mesh is fine");
    Check(rec::Judge(5, 5, exists) == Verdict::NameOverPath, "the bald-V fault is named");
    Check(rec::Judge(9, 7, exists) == Verdict::PathInName, "path in the name field is named");
    Check(rec::Judge(9, 5, exists) == Verdict::Missing, "missing file is named");

    Result r = Child("crash", [] {
        InstallPrevious(SIGSEGV);
        rec::NoteResource(0xabc123);
        rec::HoldCrashHandlers();
        Outer(nullptr);
    });
    Check(WIFEXITED(r.status) && WEXITSTATUS(r.status) == 100 + SIGSEGV, "the earlier handler still runs");
    Check(Has(r.log, "crash signal=11") && Has(r.log, "addr=0x150"), "signal and address are recorded");
    Check(Has(r.log, "frame #0 recorder_test+0x") && Has(r.log, "frame #3 "), "the stack is recorded");
    Check(Has(r.log, "resource 0xabc123") && Has(r.log, "crash end"), "recent resources follow, file is complete");

    r = Child("late", [] {
        rec::HoldCrashHandlers();
        InstallPrevious(SIGBUS); // installed after us, as Codeware may do
        rec::HoldCrashHandlers();
        raise(SIGBUS);
    });
    Check(WIFEXITED(r.status) && WEXITSTATUS(r.status) == 100 + SIGBUS && Has(r.log, "crash signal=10"),
          "a handler installed later does not silence us");

    r = Child("default", [] {
        rec::HoldCrashHandlers();
        Outer(nullptr);
    });
    Check(WIFSIGNALED(r.status) && WTERMSIG(r.status) == SIGSEGV && Has(r.log, "crash end"),
          "without an earlier handler the process still dies normally");

    r = Child("freeze", [] {
        std::mutex mutex;
        std::thread holder([&] {
            std::lock_guard lock(mutex);
            std::this_thread::sleep_for(std::chrono::milliseconds(900));
        });
        rec::SetRunning(true);
        rec::StartWatch(200);
        for (int i = 0; i < 20; ++i)
        {
            rec::Beat();
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        { std::lock_guard lock(mutex); }
        rec::Beat();
        std::this_thread::sleep_for(std::chrono::milliseconds(150));
        holder.join();
    });
    Check(Has(r.log, "freeze no_frame_for_ms=") && Has(r.log, "picture=1") && Has(r.log, "picture=2"),
          "a stopped main thread is noticed, twice");
    Check(Has(r.log, "thread 0 \"main\" libsystem_kernel.dylib+0x"), "its stack is recorded");
    Check(Has(r.log, "freeze over after"), "recovery is recorded");

    r = Child("quiet", [] {
        rec::SetRunning(true);
        rec::StartWatch(200);
        for (int i = 0; i < 40; ++i)
        {
            rec::Beat();
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        rec::SetRunning(false);
        std::this_thread::sleep_for(std::chrono::milliseconds(400));
    });
    Check(!Has(r.log, "freeze"), "a healthy run and a normal exit stay silent");
    Check(r.status == 0, "watching does not disturb the process");

    fs::create_directories(g_root / "keep");
    for (int i = 0; i < 25; ++i)
        std::ofstream(g_root / "keep" / ("session-0000-" + std::to_string(100 + i) + ".log")) << "x";
    std::ofstream(g_root / "keep" / "notes.txt") << "mine";
    rec::OpenSession((g_root / "keep").string());
    size_t kept = 0;
    for (const auto& entry : fs::directory_iterator(g_root / "keep"))
        kept += entry.path().extension() == ".log";
    Check(kept == 20 && fs::exists(g_root / "keep" / "notes.txt"), "the newest 20 sessions are kept, nothing else is touched");

    fs::remove_all(g_root);
    std::printf(g_failures ? "%d FAILED\n" : "all passed\n", g_failures);
    return g_failures ? 1 : 0;
}
