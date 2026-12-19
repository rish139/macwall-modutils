#pragma once

// Portable replacement for deps/cpcmake/include/CyberpunkMod.hpp.
// Upstream includes <winnt.h> and uses QueryPerformanceCounter. Main.cpp only
// includes this header, but the macOS build needs it to exist and compile.

#include <chrono>
#include <cstdint>
#include <map>

#include <RED4ext/CName.hpp>

namespace CyberpunkMod {

struct TimeTracker {
  inline TimeTracker() : Init(Now()), Frequency(1) {}

  inline static int64_t Now() {
    return std::chrono::duration_cast<std::chrono::microseconds>(
               std::chrono::steady_clock::now().time_since_epoch())
        .count();
  }

  inline int64_t LoopDifference() { return Second - First; }
  inline int64_t TotalDifference() { return First - Init; }

  inline void Start(uint32_t printInterval_s) {
    First = Now();
    shouldPrint = TotalDifference() / 1000000 > printInterval_s;
  }

  inline int64_t End() {
    Second = Now();
    int64_t sum = 0;
    if (shouldPrint) {
      int64_t div = TotalDifference();
      if (div != 0) {
        sum = recentCallTimes * 1000000 / div;
      } else {
        sum = -1;
      }
      Init = First;
      recentCallTimes = 0;
      shouldPrint = false;
    }
    recentCallTimes += LoopDifference();
    return sum;
  }

  int64_t Frequency;
  int64_t Init;
  int64_t First = 0;
  int64_t Second = 0;
  int64_t recentCallTimes = 0;
  bool shouldPrint = false;
};

struct Profiler {
  inline static std::map<RED4ext::CName, TimeTracker> timeTrackers;
  inline Profiler(RED4ext::CName tracker, uint32_t printInterval_s) : m_tracker(tracker) {
    timeTrackers[m_tracker].Start(printInterval_s);
  }

  inline int64_t End() { return timeTrackers[m_tracker].End(); }

  RED4ext::CName m_tracker;
};

} // namespace CyberpunkMod
