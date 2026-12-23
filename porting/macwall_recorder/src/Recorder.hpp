// MacWall Recorder: watches a session and writes down what a log usually misses. It never changes the game.
#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <string>

namespace rec
{
// ---- Session.cpp: the session file, loaded images, recent resources ----------------------------------------------
bool OpenSession(const std::string& aFolder); // creates <folder>/session-<stamp>-<pid>.log, keeps the newest 20
int SessionFd();
void Line(const char* aFormat, ...) __attribute__((format(printf, 1, 2))); // one timestamped line; not for signals
bool Off(const char* aFeature);                                           // MWREC_NO_<FEATURE>=1
int64_t NowMs();

// Reads our own memory through the kernel, so a bad address is an answer and not a crash. Signal-safe.
bool ReadMemory(uintptr_t aFrom, void* aTo, size_t aSize);
template<typename T>
bool Read(uintptr_t aFrom, T& aOut)
{
    return ReadMemory(aFrom, &aOut, sizeof(T));
}

// Signal-safe text building.
struct Text
{
    char data[512];
    size_t size = 0;
    Text& Add(const char* aText);
    Text& Hex(uint64_t aValue);
    Text& Dec(int64_t aValue);
    Text& Where(uintptr_t aAddress); // "module+0xoffset"
    void Write();                    // one line to the session file
};

void WatchImages();
void NoteResource(uint64_t aHash);
void WriteRecentResources(); // signal-safe

// Frame-pointer walk. Returns the number of return addresses stored. Signal-safe.
size_t Walk(uintptr_t aFp, uintptr_t* aOut, size_t aMax);
constexpr uintptr_t Strip(uintptr_t aPointer) { return aPointer & 0x00007FFFFFFFFFFFull; }

// ---- Crash.cpp ---------------------------------------------------------------------------------------------------
void HoldCrashHandlers(); // installs, or takes the front seat again; the handler that was there still runs after ours

// ---- Freeze.cpp --------------------------------------------------------------------------------------------------
void Beat(); // once per frame on the main thread
void SetRunning(bool aRunning);
void StartWatch(int aFreezeMs); // background thread; also keeps the crash handlers in place

// ---- Damage.cpp --------------------------------------------------------------------------------------------------
enum class Verdict
{
    Fine,
    NameOverPath, // the mesh path holds the appearance name: something wrote one field too low
    PathInName,   // the appearance name holds the path of a real file: same fault, other direction
    Missing,      // the path points to no file in any archive
};
template<typename Exists>
Verdict Judge(uint64_t aPath, uint64_t aAppearance, Exists&& aExists)
{
    if (!aPath)
        return Verdict::Fine; // no mesh is normal
    if (aPath == aAppearance)
        return Verdict::NameOverPath;
    if (aAppearance && aExists(aAppearance))
        return Verdict::PathInName;
    return aExists(aPath) ? Verdict::Fine : Verdict::Missing;
}
} // namespace rec
