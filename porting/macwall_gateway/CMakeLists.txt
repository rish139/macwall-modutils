cmake_minimum_required(VERSION 3.24)

# Minimal RED4ext guard host: no SDK address table, no hidden vault symbols. It
# uses only the loader's v1 hooking API and a registry of raw game RVAs.
set(CMAKE_OSX_ARCHITECTURES arm64)
set(CMAKE_OSX_DEPLOYMENT_TARGET "15.5" CACHE STRING "Game's macOS deployment floor")

project(macwall_gateway LANGUAGES CXX OBJCXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_OBJCXX_STANDARD 20)
set(CMAKE_OBJCXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

find_library(APPKIT_FRAMEWORK AppKit REQUIRED)

add_library(macwall_gateway SHARED src/Main.cpp src/ProcessState.mm)

target_include_directories(macwall_gateway PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}/../../upstream/RED4ext.SDK-macos/include"
)

target_link_libraries(macwall_gateway PRIVATE ${APPKIT_FRAMEWORK})

set_target_properties(macwall_gateway PROPERTIES
  PREFIX ""
  OUTPUT_NAME "macwall_gateway"
  SUFFIX ".dylib"
  CXX_VISIBILITY_PRESET default
  VISIBILITY_INLINES_HIDDEN OFF
  LINK_FLAGS "-undefined dynamic_lookup"
)
