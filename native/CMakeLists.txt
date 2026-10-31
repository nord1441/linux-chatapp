cmake_minimum_required(VERSION 3.16)
project(mmdchat CXX C)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

# ---------------------------------------------------------------------------
# Host unit tests for the pure blend logic (Blend.h): BlendTest only.
# ---------------------------------------------------------------------------
option(BUILD_HOST_TESTS "Build host-side unit tests only" OFF)
if(BUILD_HOST_TESTS)
    add_executable(BlendTest test/BlendTest.cpp)
    target_include_directories(BlendTest PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
    return()
endif()

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()
# Bullet physics + Saba CPU skinning are far too slow unoptimized.
set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -O2")
set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -O2")

set(THIRD_PARTY ${CMAKE_CURRENT_SOURCE_DIR}/third_party)

find_package(PkgConfig REQUIRED)
pkg_check_modules(EPOXY REQUIRED IMPORTED_TARGET epoxy)

# glm / spdlog: header-only. spdlog is the old v0.16.3 API Saba's Log.cpp expects.
add_library(glm INTERFACE)
target_include_directories(glm SYSTEM INTERFACE ${THIRD_PARTY}/glm)
add_library(spdlog INTERFACE)
target_include_directories(spdlog SYSTEM INTERFACE ${THIRD_PARTY}/spdlog/include)

# Bullet: only the library targets under src/ (no demos/extras/GL), static.
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(BUILD_BULLET2_DEMOS OFF CACHE BOOL "" FORCE)
set(BUILD_CPU_DEMOS OFF CACHE BOOL "" FORCE)
set(BUILD_OPENGL3_DEMOS OFF CACHE BOOL "" FORCE)
set(BUILD_UNIT_TESTS OFF CACHE BOOL "" FORCE)
set(BUILD_EXTRAS OFF CACHE BOOL "" FORCE)
set(BUILD_PYBULLET OFF CACHE BOOL "" FORCE)
set(BUILD_BULLET3 OFF CACHE BOOL "" FORCE)
set(USE_GLUT OFF CACHE BOOL "" FORCE)
set(INSTALL_LIBS OFF CACHE BOOL "" FORCE)
file(STRINGS ${THIRD_PARTY}/bullet3/VERSION BULLET_VERSION)
include_directories(${THIRD_PARTY}/bullet3/src)
add_subdirectory(${THIRD_PARTY}/bullet3/src bullet3_build EXCLUDE_FROM_ALL)

# Saba MMD core only (Base + Model/MMD); the viewer is not built.
file(GLOB SABA_MMD_SRC
    ${THIRD_PARTY}/saba/src/Saba/Model/MMD/*.cpp
    ${THIRD_PARTY}/saba/src/Saba/Base/*.cpp)
add_library(saba_mmd STATIC ${SABA_MMD_SRC})
target_include_directories(saba_mmd PUBLIC ${THIRD_PARTY}/saba/src ${THIRD_PARTY}/bullet3/src)
# Old third-party code relies on transitive standard includes newer libstdc++ dropped.
target_compile_options(saba_mmd PRIVATE "SHELL:-include cstdint" "SHELL:-include cstring" -w)
target_link_libraries(saba_mmd PUBLIC glm spdlog BulletDynamics BulletCollision LinearMath)

add_library(mmdchat SHARED CApi.cpp MmdRenderer.cpp)
target_include_directories(mmdchat PRIVATE ${THIRD_PARTY}/stb)
target_link_libraries(mmdchat PRIVATE saba_mmd glm spdlog PkgConfig::EPOXY)
set_target_properties(mmdchat PROPERTIES CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN ON)
target_link_options(mmdchat PRIVATE -Wl,--no-undefined)

install(TARGETS mmdchat LIBRARY DESTINATION ${CMAKE_INSTALL_PREFIX}/lib)
