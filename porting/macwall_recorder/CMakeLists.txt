cmake_minimum_required(VERSION 3.24)

# MacWall Recorder: watch-only plugin that writes one file per game session. Uses the loader's v1 API, two raw game
# functions behind byte checks, and no SDK address table.
#   cmake -S porting/macwall_recorder -B out/macwall-recorder-build -G Ninja -DCMAKE_BUILD_TYPE=Release
#   cmake --build out/macwall-recorder-build && out/macwall-recorder-build/recorder_test
set(CMAKE_OSX_ARCHITECTURES arm64)
set(CMAKE_OSX_DEPLOYMENT_TARGET "15.5" CACHE STRING "Game's macOS deployment floor")
project(macwall_recorder LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
add_compile_options(-Wall -Wextra -fno-omit-frame-pointer)

add_library(macwall_recorder SHARED src/Main.cpp src/Session.cpp src/Crash.cpp src/Freeze.cpp src/Damage.cpp)
target_include_directories(macwall_recorder SYSTEM PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}/../../upstream/RED4ext.SDK-macos/include")
target_compile_definitions(macwall_recorder PRIVATE RED4EXT_HEADER_ONLY)
set_target_properties(macwall_recorder PROPERTIES PREFIX "" SUFFIX ".dylib"
  CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN ON)

add_executable(recorder_test tests/recorder_test.cpp src/Session.cpp src/Crash.cpp src/Freeze.cpp)
target_include_directories(recorder_test PRIVATE src)
