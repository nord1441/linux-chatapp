//
// MmdRenderer: native GLES 3.0 renderer for an MMD (PMX) model. Wraps Saba's
// MMD model core (saba::PMXModel). On Linux the background (image / video /
// gradient) is a GTK widget below the GtkGLArea, so frames are cleared to
// transparent and the model is written with premultiplied alpha.
//
// Idle VMDs are merged and looped (30 fps, fmod looping) with Bullet physics;
// one-shot action VMDs and expression morph overrides are blended on top.
//
// All methods except prepareModel() must be called with the GL context current
// (the GtkGLArea's, on the GTK main thread). prepareModel() does the slow CPU
// part of a load (PMX parse, physics setup, VMD merge, texture decode) without
// touching GL, so it can run on a worker thread; adoptModel() then uploads.
//
#ifndef MMDWALL_MMD_RENDERER_H_
#define MMDWALL_MMD_RENDERER_H_

#include <atomic>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include <epoxy/gl.h>

#include "Blend.h"

namespace saba {
class PMXModel;
class VMDAnimation;
}

namespace mmdwall {

// Result of the GL-free half of a model load (see MmdRenderer::prepareModel).
struct PreparedModel;

// Slow, GL-free part of a load: parses the PMX, sets up physics, merges the
// idle VMDs and decodes every texture. Thread-safe (touches no renderer).
// modelRc: 0 ok or the loadModel codes below. motionRc: 0 = all VMDs merged
// (or none requested), >0 = only that many merged, <0 = loadMotions codes.
// Returns null when the model itself failed.
PreparedModel* prepareModel(const char* pmxPath, const char* const* vmdPaths, int vmdCount,
                            int* modelRc, int* motionRc);
void freePreparedModel(PreparedModel* p);

class MmdRenderer {
public:
    MmdRenderer();
    ~MmdRenderer();

    MmdRenderer(const MmdRenderer&) = delete;
    MmdRenderer& operator=(const MmdRenderer&) = delete;

    // Compile shaders, create GL objects, set baseline GL state.
    bool initGl();

    // Surface resize -- updates viewport-derived projection and the quad.
    void resize(int w, int h);

    // Takes ownership of [p] (from prepareModel) and uploads its GL buffers and
    // textures, replacing any loaded model. Returns 0 or a negative loadModel code.
    int adoptModel(PreparedModel* p);

    // Drops the current model (nothing is drawn until the next load).
    void unloadModel();

    // Error codes (prepareModel / adoptModel):
    //   -1 null path, -2 called before initGl, -3 PMX parse failed,
    //   -4 model has no vertices, -5 unexpected index element size.

    // Idle motions are MERGED into one looping animation by prepareModel()
    // (MMD-standard layering: e.g. body motion + facial). Motion codes:
    //   -1 null/empty paths, -2 no model, -3 none could be applied,
    //   -4 VMDAnimation::Create failed.

    // --- Expression morph overrides (Task 3) ---------------------------------
    // Override a morph (by its Japanese PMX name, UTF-8) with `weight`, fading
    // linearly from its current override value over fadeSeconds. Applied after
    // the idle/action VMD evaluation each frame. Unknown names are ignored.
    void setMorphOverride(const std::string& name, float weight, float fadeSeconds);
    // Fade every override to 0 over fadeSeconds, then hand the morphs back to the VMD.
    void clearMorphOverrides(float fadeSeconds);

    // --- One-shot action VMD (Task 3) -----------------------------------------
    // Play `vmdPath` once over the idle loop: crossfade in over fadeSeconds from
    // the start, crossfade back to idle over fadeSeconds ending at the action's
    // last frame, then drop it (idle continues). If an action is already
    // playing it is not cut: it fades out from its current weight over the new
    // fadeSeconds while the new one fades in (a third call during that overlap
    // drops the oldest, already-fading action).
    // Returns 0 on success or a negative error code (nothing changes on error):
    //   -1 null/empty path, -2 no model loaded, -3 VMD unreadable/unparsable,
    //   -4 VMDAnimation::Create/Add failed, -5 motion has no length (max key 0).
    int playAction(const char* vmdPath, float fadeSeconds);

    // Set model placement: screen-space offset (x, y), uniform scale, and
    // rotation about the Y axis in degrees. landscapeOffsetX/Y are extra NDC-like
    // offsets applied ONLY when the surface is landscape (width > height), letting
    // the user reposition the model on wide/tablet screens without affecting the
    // portrait layout.
    void setTransform(float x, float y, float scale, float rotYDeg,
                      float landscapeOffsetX, float landscapeOffsetY);

    // Enable/disable sphere (environment-reflection) map application. Off by default.
    void setSphereEnabled(bool enabled) { m_sphereEnabled = enabled; }

    // Draw one frame: clear to transparent, then the animated model.
    void renderFrame(double elapsedSeconds);

    // Signal that the next renderFrame() call should reset m_lastElapsed to
    // elapsedSeconds (producing dt=0) instead of computing the normal delta.
    // Call this (via JNI) when the wallpaper becomes visible again after a
    // pause, so physics doesn't take a maxed-out step on the first resumed frame.
    // Thread-safe: sets an atomic flag that renderFrame() consumes.
    void resetFrameClock();

    // Release all GL + model resources.
    void destroy();

private:
    // Per-material GL texture set (0 == "use placeholder / none").
    struct MaterialTextures {
        GLuint texture = 0;       // diffuse / base texture
        GLuint spTexture = 0;     // sphere map
        GLuint toonTexture = 0;   // toon ramp
        bool hasTexture = false;
        bool hasSpTexture = false;
        bool hasToonTexture = false;
        int spMode = 0;           // 0 none, 1 mul, 2 add
    };

    // Upload decoded RGBA8 pixels as a texture (0 on failure).
    GLuint uploadTexture(const uint8_t* rgba, int w, int h, bool clampToEdge);

    // Lazily create a 1x1 magenta placeholder texture (shared).
    GLuint placeholderTexture();

    // Lazily create a neutral shadow→light grayscale toon ramp (shared). Used
    // when a model's toon texture (often a shared MMD toon like toon01.bmp that
    // isn't shipped with the model) fails to load — avoids tinting the model
    // magenta and still gives soft cel shading.
    GLuint defaultToonTexture();

    void releaseModelGl();
    // Reset every node's animation TRS to identity, morph weights to 0 and IK to
    // enabled, so each frame's pose is rebuilt only from this frame's VMDs.
    void resetAnimationPose();
    // Drop action + overrides (model reload / destroy).
    void resetActionAndOverrides();
    void uploadVertices();
    void computeMatrices(float outWV[16], float outWVP[16]) const;

    // GL program + uniform locations for the MMD toon shader.
    GLuint m_program = 0;
    GLint m_uWV = -1, m_uWVP = -1;
    GLint m_uAlpha = -1, m_uDiffuse = -1, m_uAmbient = -1, m_uSpecular = -1, m_uSpecularPower = -1;
    GLint m_uLightColor = -1, m_uLightDir = -1;
    GLint m_uTexMode = -1, m_uTex = -1, m_uTexMulFactor = -1, m_uTexAddFactor = -1;
    GLint m_uToonTexMode = -1, m_uToonTex = -1, m_uToonTexMulFactor = -1, m_uToonTexAddFactor = -1;
    GLint m_uSphereTexMode = -1, m_uSphereTex = -1, m_uSphereTexMulFactor = -1, m_uSphereTexAddFactor = -1;

    // Edge/outline pass (MMD-style toon contour).
    GLuint m_edgeProgram = 0;
    GLint m_eWV = -1, m_eWVP = -1, m_eScreenSize = -1, m_eEdgeSize = -1, m_eEdgeColor = -1;

    // GL geometry buffers.
    GLuint m_vao = 0;
    GLuint m_posVbo = 0;
    GLuint m_norVbo = 0;
    GLuint m_uvVbo = 0;
    GLuint m_ibo = 0;
    GLenum m_indexType = GL_UNSIGNED_INT; // derived from index element size
    GLsizei m_vertexCount = 0;

    GLuint m_placeholderTex = 0;
    GLuint m_defaultToonTex = 0;

    // Whether sphere (environment-reflection) maps are applied. Default off.
    bool m_sphereEnabled = false;

    // Model stored as shared_ptr so VMDAnimation::Create() can share ownership
    // (its signature is Create(std::shared_ptr<MMDModel>)).
    std::shared_ptr<saba::PMXModel> m_model;
    std::vector<MaterialTextures> m_materialTextures;
    std::vector<GLuint> m_ownedTextures; // each model texture once (materials may share)
    std::string m_modelDir; // directory of the loaded PMX, for resolving textures

    // VMD animation (Task 3.1). Null when no motion is loaded (bind-pose path).
    std::unique_ptr<saba::VMDAnimation> m_vmdAnim;
    float m_maxFrame = 0.0f; // max key time from GetMaxKeyTime(), in VMD frames

    // One-shot action (Task 3). Null when no action is playing.
    std::unique_ptr<saba::VMDAnimation> m_actionAnim;
    double m_actionDuration = 0.0;   // seconds (max key / 30)
    double m_actionFade = 0.0;       // seconds
    double m_actionStart = 0.0;      // renderFrame clock at the action's first frame
    bool m_actionStartPending = false; // start latched on the next renderFrame

    // Action replaced while still playing: fades out from its weight at the swap.
    std::unique_ptr<saba::VMDAnimation> m_outgoingAnim;
    double m_outgoingStart = 0.0;    // its own start (keeps its own timeline)
    double m_outgoingDuration = 0.0;
    float m_outgoingW0 = 0.0f;       // its actionWeight latched at the swap
    double m_swapTime = 0.0;         // latched with m_actionStart (same frame)

    // Morph overrides (Task 3), timed on m_clock.
    MorphOverrides m_morphOverrides;
    // Last elapsedSeconds seen by renderFrame(); timebase for overrides set
    // between frames (JNI calls arrive on the render thread between frames).
    double m_clock = 0.0;

    // Physics timestep tracking (Task 3.2).
    // Reset to 0 on model/motion (re)load so first frame delta is 0, not the
    // entire time since app start (which would explode the Bullet simulation).
    double m_lastElapsed = 0.0;

    // Set by resetFrameClock() (called via JNI from the render thread on resume).
    // Consumed by renderFrame(): when true, sets m_lastElapsed = elapsedSeconds
    // so dt=0 for that frame, then clears the flag. Atomic to allow the call from
    // any thread safely, though in practice only the render thread calls it.
    std::atomic<bool> m_resetFrameClock{false};

    // Placement / camera.
    int m_surfaceW = 1;
    int m_surfaceH = 1;
    float m_transX = 0.0f;
    float m_transY = 0.0f;
    float m_scale = 1.0f;
    float m_rotYDeg = 0.0f;
    // Extra offset applied only in landscape orientation (m_surfaceW > m_surfaceH).
    float m_landscapeOffsetX = 0.0f;
    float m_landscapeOffsetY = 0.0f;

};

} // namespace mmdwall

#endif // MMDWALL_MMD_RENDERER_H_
