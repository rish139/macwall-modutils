cmake_minimum_required(VERSION 3.24)

# macwall_observer: measure-only Metal pass profiler and light frame telemetry for the
# Epic 2.5 macOS game. It swizzles the private driver classes of the game's Metal
# device (the same structure as porting/macwall_gateway) and never changes what the
# game renders. It is an observer: no optimization code, and no hook points or config keys for
# any. Two future directions are kept open (an optimizer mode in this plugin, or a separate
# optimizer plugin built on what it measures); neither is designed, decided or scheduled. The
# opt-in fg_motion_from_scaler experiment is off by default and saves no GPU time.
set(CMAKE_OSX_ARCHITECTURES arm64)
set(CMAKE_OSX_DEPLOYMENT_TARGET "15.5" CACHE STRING "Game's macOS deployment floor")

project(macwall_observer VERSION 0.5.0 LANGUAGES CXX OBJCXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_OBJCXX_STANDARD 20)
set(CMAKE_OBJCXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

find_library(METALFX_FRAMEWORK MetalFX REQUIRED)
find_library(METAL_FRAMEWORK Metal REQUIRED)
find_library(QUARTZCORE_FRAMEWORK QuartzCore REQUIRED)
find_library(FOUNDATION_FRAMEWORK Foundation REQUIRED)

add_library(macwall_observer SHARED
  src/Main.cpp
  src/Hooks.mm
  src/Telemetry.mm
  src/Profile.mm
  src/Control.mm
)

target_include_directories(macwall_observer PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}/../../upstream/RED4ext.SDK-macos/include"
  "${CMAKE_CURRENT_SOURCE_DIR}/src"
)

target_compile_options(macwall_observer PRIVATE -Wall -Wextra)

target_link_libraries(macwall_observer PRIVATE
  ${METALFX_FRAMEWORK}
  ${METAL_FRAMEWORK}
  ${QUARTZCORE_FRAMEWORK}
  ${FOUNDATION_FRAMEWORK}
)

set_target_properties(macwall_observer PROPERTIES
  PREFIX ""
  OUTPUT_NAME "macwall_observer"
  SUFFIX ".dylib"
  CXX_VISIBILITY_PRESET default
  VISIBILITY_INLINES_HIDDEN OFF
  LINK_FLAGS "-undefined dynamic_lookup"
)
