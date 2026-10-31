//
// C ABI over MmdRenderer for the Python app (ctypes). Every function except
// mmd_prepare / mmd_free_prepared must run with the GtkGLArea context current.
// ctypes releases the GIL during these calls, so mmd_prepare can run on a
// worker thread while the UI keeps going.
//
#include "GlUtil.h"
#include "MmdRenderer.h"

#include <exception>
#include <string>

using mmdwall::MmdRenderer;
using mmdwall::PreparedModel;

#define MMD_API extern "C" __attribute__((visibility("default")))

namespace {
MmdRenderer* R(void* h) { return static_cast<MmdRenderer*>(h); }
}

MMD_API void* mmd_create() {
    try { return new MmdRenderer(); } catch (...) { return nullptr; }
}

MMD_API int mmd_init_gl(void* h) {
    if (h == nullptr) return 0;
    try { return R(h)->initGl() ? 1 : 0; } catch (...) { return 0; }
}

MMD_API void mmd_resize(void* h, int w, int hgt) {
    if (h != nullptr) R(h)->resize(w, hgt);
}

MMD_API void* mmd_prepare(const char* pmx, const char* const* vmds, int count, int* modelRc, int* motionRc) {
    try {
        return mmdwall::prepareModel(pmx, vmds, count, modelRc, motionRc);
    } catch (const std::exception& e) {
        MMDWALL_LOGE("mmd_prepare: %s", e.what());
    } catch (...) {
        MMDWALL_LOGE("mmd_prepare: unknown exception");
    }
    if (modelRc) *modelRc = -3;
    if (motionRc) *motionRc = -2;
    return nullptr;
}

MMD_API void mmd_free_prepared(void* p) {
    mmdwall::freePreparedModel(static_cast<PreparedModel*>(p));
}

MMD_API int mmd_adopt(void* h, void* prepared) {
    if (h == nullptr) { mmd_free_prepared(prepared); return -2; }
    try { return R(h)->adoptModel(static_cast<PreparedModel*>(prepared)); } catch (...) { return -3; }
}

MMD_API void mmd_unload(void* h) {
    if (h != nullptr) R(h)->unloadModel();
}

MMD_API void mmd_set_morph(void* h, const char* name, float weight, float fade) {
    if (h != nullptr && name != nullptr) R(h)->setMorphOverride(std::string(name), weight, fade);
}

MMD_API void mmd_clear_morphs(void* h, float fade) {
    if (h != nullptr) R(h)->clearMorphOverrides(fade);
}

MMD_API int mmd_play_action(void* h, const char* vmd, float fade) {
    if (h == nullptr) return -2;
    try { return R(h)->playAction(vmd, fade); } catch (...) { return -4; }
}

MMD_API void mmd_set_transform(void* h, float x, float y, float scale, float rotYDeg) {
    if (h != nullptr) R(h)->setTransform(x, y, scale, rotYDeg, 0.0f, 0.0f);
}

MMD_API void mmd_set_sphere_enabled(void* h, int enabled) {
    if (h != nullptr) R(h)->setSphereEnabled(enabled != 0);
}

MMD_API int mmd_render(void* h, double elapsed) {
    if (h == nullptr) return 0;
    try { R(h)->renderFrame(elapsed); return 1; } catch (...) { return 0; }
}

MMD_API void mmd_reset_clock(void* h) {
    if (h != nullptr) R(h)->resetFrameClock();
}

MMD_API void mmd_destroy(void* h) {
    if (h == nullptr) return;
    try { R(h)->destroy(); } catch (...) {}
    delete R(h);
}
