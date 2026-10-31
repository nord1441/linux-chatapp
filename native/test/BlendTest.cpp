// Host-side unit tests for Blend.h (pure logic, no Android/Saba/GL deps).
//
// Build & run on the dev host (no system gcc/clang/libc headers available, so
// Zig 0.13.0 -- unpacked to ~/Android/zig -- is used as the host C++ compiler
// via the tiny wrapper scripts ~/Android/zig/zig-cc / ~/Android/zig/zig-cxx,
// each of which is just `exec <zig> cc|c++ "$@"`). From the repo root:
//
//   CMAKE=~/Android/sdk/cmake/3.22.1/bin
//   $CMAKE/cmake -S app/src/main/cpp -B build/host -G Ninja \
//       -DCMAKE_MAKE_PROGRAM=$CMAKE/ninja \
//       -DCMAKE_C_COMPILER=$HOME/Android/zig/zig-cc \
//       -DCMAKE_CXX_COMPILER=$HOME/Android/zig/zig-cxx \
//       -DBUILD_HOST_TESTS=ON
//   $CMAKE/cmake --build build/host && build/host/BlendTest
//
// Any host C++17 compiler works too (plain `cmake -S ... -DBUILD_HOST_TESTS=ON`).
// Exit code 0 == all tests passed.

#include "Blend.h"

#include <cmath>
#include <cstdio>
#include <limits>
#include <string>
#include <vector>

namespace {

int g_failures = 0;
int g_checks = 0;

void checkNear(double actual, double expected, const char* expr, int line) {
    ++g_checks;
    if (!(std::fabs(actual - expected) <= 1e-5)) { // NaN fails too
        ++g_failures;
        std::printf("FAIL line %d: %s == %f, expected %f\n", line, expr, actual, expected);
    }
}

void checkTrue(bool cond, const char* expr, int line) {
    ++g_checks;
    if (!cond) {
        ++g_failures;
        std::printf("FAIL line %d: %s\n", line, expr);
    }
}

#define CHECK_NEAR(a, e) checkNear((a), (e), #a, __LINE__)
#define CHECK(c) checkTrue((c), #c, __LINE__)

using mmdwall::actionWeight;
using mmdwall::blendWeight;
using mmdwall::MorphOverrides;
using mmdwall::outgoingActionWeight;

void testBlendWeight() {
    // Pinned by the brief.
    CHECK_NEAR(blendWeight(0.0, 0.3), 0.0);
    CHECK_NEAR(blendWeight(0.15, 0.3), 0.5);
    CHECK_NEAR(blendWeight(1.0, 0.3), 1.0);
    CHECK_NEAR(blendWeight(0.0, 0.0), 1.0);
    CHECK_NEAR(blendWeight(0.5, -1.0), 1.0);
    // Edges: clamps below 0, exactly 1 at the end of the fade.
    CHECK_NEAR(blendWeight(-0.2, 0.3), 0.0);
    CHECK_NEAR(blendWeight(0.3, 0.3), 1.0);
}

void testActionWeight() {
    // 2 s action, 0.3 s fades: fade in, hold, fade out ending at the last frame.
    CHECK_NEAR(actionWeight(0.0, 2.0, 0.3), 0.0);
    CHECK_NEAR(actionWeight(0.15, 2.0, 0.3), 0.5);
    CHECK_NEAR(actionWeight(0.3, 2.0, 0.3), 1.0);
    CHECK_NEAR(actionWeight(1.0, 2.0, 0.3), 1.0);
    CHECK_NEAR(actionWeight(1.85, 2.0, 0.3), 0.5);
    CHECK_NEAR(actionWeight(2.0, 2.0, 0.3), 0.0);
    CHECK_NEAR(actionWeight(5.0, 2.0, 0.3), 0.0);
    CHECK_NEAR(actionWeight(-1.0, 2.0, 0.3), 0.0);
    // Action shorter than both fades: triangle that never reaches 1.
    CHECK_NEAR(actionWeight(0.2, 0.4, 0.3), 0.2 / 0.3);
    // No fade: full weight for the whole action, 0 once finished.
    CHECK_NEAR(actionWeight(0.0, 2.0, 0.0), 1.0);
    CHECK_NEAR(actionWeight(1.99, 2.0, 0.0), 1.0);
    CHECK_NEAR(actionWeight(2.0, 2.0, 0.0), 0.0);
    // Zero-length action: nothing to play.
    CHECK_NEAR(actionWeight(0.0, 0.0, 0.3), 0.0);
}

void testOutgoingActionWeight() {
    // An action replaced mid-play fades out from the weight it had at the swap.
    // Continuity at the swap: exactly the latched weight.
    CHECK_NEAR(outgoingActionWeight(0.8f, 0.0, 0.3), 0.8);
    // Linear fade to 0 over the new action's fade (mirror of its fade-in).
    CHECK_NEAR(outgoingActionWeight(0.8f, 0.15, 0.3), 0.4);
    CHECK_NEAR(outgoingActionWeight(0.8f, 0.3, 0.3), 0.0);
    CHECK_NEAR(outgoingActionWeight(0.8f, 5.0, 0.3), 0.0);
    // Clock before the swap frame: still the latched weight (no overshoot).
    CHECK_NEAR(outgoingActionWeight(1.0f, -0.1, 0.3), 1.0);
    // No fade: gone immediately.
    CHECK_NEAR(outgoingActionWeight(1.0f, 0.0, 0.0), 0.0);
    // Outgoing + incoming fades sum to w0 at the start and the incoming is
    // already at full weight when the outgoing reaches 0.
    CHECK_NEAR(outgoingActionWeight(1.0f, 0.1, 0.3) + actionWeight(0.1, 2.0, 0.3), 1.0);
}

void testMorphOverridesBrief() {
    // Pinned by the brief.
    MorphOverrides m;
    m.set("笑い", 1.0f, 0.0, 0.3);
    CHECK_NEAR(m.valueAt("笑い", 0.15), 0.5);
    m.clear(1.0, 0.3);
    CHECK_NEAR(m.valueAt("笑い", 1.3), 0.0);
}

void testMorphOverridesEdges() {
    MorphOverrides m;
    // Unknown name -> 0, and not active.
    CHECK_NEAR(m.valueAt("unknown", 0.0), 0.0);
    CHECK(!m.has("unknown", 0.0));

    // Start of fade == 0, end == target, beyond == target.
    m.set("笑い", 1.0f, 0.0, 0.3);
    CHECK_NEAR(m.valueAt("笑い", 0.0), 0.0);
    CHECK_NEAR(m.valueAt("笑い", 0.3), 1.0);
    CHECK_NEAR(m.valueAt("笑い", 10.0), 1.0);
    CHECK(m.has("笑い", 10.0));

    // A second set() during an active fade starts from the CURRENT value.
    MorphOverrides r;
    r.set("怒り", 1.0f, 0.0, 0.3);       // at 0.15 -> 0.5
    r.set("怒り", 0.0f, 0.15, 0.3);      // fade 0.5 -> 0 over [0.15, 0.45]
    CHECK_NEAR(r.valueAt("怒り", 0.15), 0.5);
    CHECK_NEAR(r.valueAt("怒り", 0.30), 0.25);
    CHECK_NEAR(r.valueAt("怒り", 0.45), 0.0);
    // Explicit set to 0 stays an active override (mutes the VMD value).
    CHECK(r.has("怒り", 1.0));

    // Non-finite targets are rejected; the existing override is untouched.
    MorphOverrides nf;
    nf.set("笑い", 0.5f, 0.0, 0.0);
    nf.set("笑い", std::numeric_limits<float>::quiet_NaN(), 1.0, 0.3);
    nf.set("笑い", std::numeric_limits<float>::infinity(), 1.0, 0.3);
    nf.set("怒り", std::numeric_limits<float>::quiet_NaN(), 1.0, 0.0);
    CHECK_NEAR(nf.valueAt("笑い", 1.15), 0.5);
    CHECK(!nf.has("怒り", 1.0));

    // fadeSec <= 0 -> immediate.
    MorphOverrides i;
    i.set("まばたき", 0.8f, 2.0, 0.0);
    CHECK_NEAR(i.valueAt("まばたき", 2.0), 0.8);

    // clear() fades from the current value; entry is gone after the fade.
    MorphOverrides c;
    c.set("笑い", 1.0f, 0.0, 0.3);
    c.clear(0.15, 0.3);                  // 0.5 -> 0 over [0.15, 0.45]
    CHECK_NEAR(c.valueAt("笑い", 0.30), 0.25);
    CHECK(c.has("笑い", 0.30));
    CHECK(!c.has("笑い", 0.45));
    CHECK_NEAR(c.valueAt("笑い", 0.45), 0.0);

    // set() during a clear fade-out resumes from the current value.
    c.set("笑い", 1.0f, 0.30, 0.3);      // 0.25 -> 1 over [0.30, 0.60]
    CHECK_NEAR(c.valueAt("笑い", 0.30), 0.25);
    CHECK_NEAR(c.valueAt("笑い", 0.45), 0.625);
    CHECK(c.has("笑い", 5.0));

    // clear with no fade -> immediately inactive.
    c.clear(1.0, 0.0);
    CHECK(!c.has("笑い", 1.0));
    CHECK_NEAR(c.valueAt("笑い", 1.0), 0.0);
}

void testMorphOverridesForEach() {
    MorphOverrides m;
    m.set("a", 1.0f, 0.0, 0.0);
    m.set("b", 0.5f, 0.0, 0.0);
    m.clear(1.0, 0.5);
    m.set("b", 0.5f, 1.0, 0.0); // b re-asserted, a fading out

    std::vector<std::string> names;
    float sum = 0.0f;
    m.forEachActive(1.25, [&](const std::string& n, float v) { names.push_back(n); sum += v; });
    CHECK(names.size() == 2);
    CHECK_NEAR(sum, 0.5 + 0.5);

    names.clear();
    m.forEachActive(1.5, [&](const std::string& n, float) { names.push_back(n); });
    CHECK(names.size() == 1 && names[0] == "b");
    // Finished fade-outs are pruned from storage.
    CHECK(m.size() == 1);
}

} // namespace

int main() {
    testBlendWeight();
    testActionWeight();
    testOutgoingActionWeight();
    testMorphOverridesBrief();
    testMorphOverridesEdges();
    testMorphOverridesForEach();
    if (g_failures == 0) {
        std::printf("BlendTest: all %d checks passed\n", g_checks);
        return 0;
    }
    std::printf("BlendTest: %d/%d checks FAILED\n", g_failures, g_checks);
    return 1;
}
