//
// Blend.h: pure, header-only blend/fade helpers used by MmdRenderer for
//   - morph (facial expression) overrides with timed fades, and
//   - the crossfade weight of a one-shot action VMD over the idle loop.
//
// Deliberately free of Android / Saba / GL includes so it compiles and is unit
// tested on the host (see test/BlendTest.cpp). All times are in seconds on the
// same clock the renderer passes to renderFrame().
//
#ifndef MMDWALL_BLEND_H_
#define MMDWALL_BLEND_H_

#include <cmath>
#include <map>
#include <string>
#include <utility>

namespace mmdwall {

// Linear fade progress: elapsed/duration clamped to [0, 1].
// duration <= 0 means "no fade" -> 1 (instant).
inline float blendWeight(double elapsed, double duration) {
    if (!(duration > 0.0)) return 1.0f;
    const double w = elapsed / duration;
    if (w <= 0.0) return 0.0f;
    if (w >= 1.0) return 1.0f;
    return static_cast<float>(w);
}

// Weight of a one-shot action that started at t=0 and lasts `duration`
// seconds: fades in over `fade` from the start and fades back out over `fade`
// so it reaches 0 exactly at the action's last frame. Outside [0, duration)
// the action contributes nothing (0). If the action is shorter than two fades,
// the two ramps meet below 1 (a triangle), which is still continuous.
inline float actionWeight(double t, double duration, double fade) {
    if (!(t >= 0.0) || !(t < duration)) return 0.0f;
    const float in = blendWeight(t, fade);
    const float out = blendWeight(duration - t, fade);
    return in < out ? in : out;
}

// Weight of an action that was REPLACED by a new one while still playing.
// `w0` is the outgoing action's weight latched at the swap (its actionWeight
// at that moment); it fades linearly to 0 over the incoming action's fade, so
// at the swap frame the blended pose is unchanged (continuity) and the
// incoming fade-in starts from the current pose instead of from idle.
inline float outgoingActionWeight(float w0, double sinceSwap, double fade) {
    return w0 * (1.0f - blendWeight(sinceSwap, fade));
}

// Per-morph-name override values with linear fades.
//
// Semantics:
//  - set(name, target, now, fade): the morph's value fades linearly from its
//    CURRENT override value at `now` (0 if it had none) to `target`. A set()
//    while a previous fade (or a clear fade-out) is running starts from the
//    value at `now`, so there is never a jump. Non-finite targets are ignored.
//  - clear(now, fade): every override fades from its current value to 0 and
//    is then dropped (has() turns false at now+fade), handing the morph back
//    to whatever the VMD evaluated.
//  - valueAt(name, now): the override value; 0 for unknown names.
//  - has(name, now): whether the override currently owns the morph. An
//    explicit set(name, 0, ...) stays active (it mutes the VMD's value).
struct MorphOverrides {
    // Non-finite targets (NaN/inf) are ignored, leaving any override untouched.
    void set(const std::string& name, float target, double now, double fadeSec) {
        if (!std::isfinite(target)) return;
        const float from = valueAt(name, now);
        Entry& e = m_entries[name];
        e.from = from;
        e.to = target;
        e.start = now;
        e.fade = fadeSec;
        e.releasing = false;
    }

    void clear(double now, double fadeSec) {
        for (auto& kv : m_entries) {
            Entry& e = kv.second;
            const float cur = e.value(now);
            e.from = cur;
            e.to = 0.0f;
            e.start = now;
            e.fade = fadeSec;
            e.releasing = true;
        }
        if (!(fadeSec > 0.0)) m_entries.clear();
    }

    float valueAt(const std::string& name, double now) const {
        auto it = m_entries.find(name);
        if (it == m_entries.end()) return 0.0f;
        return it->second.value(now);
    }

    bool has(const std::string& name, double now) const {
        auto it = m_entries.find(name);
        return it != m_entries.end() && !it->second.finishedRelease(now);
    }

    // Calls f(name, value) for each active override at `now`. Entries whose
    // clear() fade-out has completed are pruned first.
    template <class F>
    void forEachActive(double now, F&& f) {
        for (auto it = m_entries.begin(); it != m_entries.end();) {
            if (it->second.finishedRelease(now)) {
                it = m_entries.erase(it);
            } else {
                f(it->first, it->second.value(now));
                ++it;
            }
        }
    }

    size_t size() const { return m_entries.size(); }

private:
    struct Entry {
        float from = 0.0f;
        float to = 0.0f;
        double start = 0.0;
        double fade = 0.0;
        bool releasing = false; // true after clear(): drop once fade completes

        float value(double now) const {
            const float w = blendWeight(now - start, fade);
            return from + (to - from) * w;
        }
        bool finishedRelease(double now) const {
            return releasing && blendWeight(now - start, fade) >= 1.0f;
        }
    };

    std::map<std::string, Entry> m_entries;
};

} // namespace mmdwall

#endif // MMDWALL_BLEND_H_
