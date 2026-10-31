#include "MmdRenderer.h"
#include "GlUtil.h"

#include <cstring>
#include <cmath>
#include <map>

#include <glm/glm.hpp>
#include <glm/gtc/matrix_transform.hpp>
#include <glm/gtc/type_ptr.hpp>

#include <Saba/Model/MMD/PMXModel.h>
#include <Saba/Model/MMD/MMDMaterial.h>
#include <Saba/Model/MMD/VMDFile.h>
#include <Saba/Model/MMD/VMDAnimation.h>

// stb_image: single-header decoder. Implementation lives in this TU only.
#define STB_IMAGE_IMPLEMENTATION
#include <stb_image.h>

namespace mmdwall {

namespace {

// MMD toon shader ported to GLES 3.0 from
// third_party/saba/viewer/Saba/Viewer/resource/shader/mmd.{vert,frag}.
// Shadow-map paths are removed (not used in Phase 2); diffuse + ambient +
// toon ramp + sphere map (mul/add) + specular are preserved.
const char* kVertSrc = R"(#version 300 es
precision highp float;
layout(location = 0) in vec3 in_Pos;
layout(location = 1) in vec3 in_Nor;
layout(location = 2) in vec2 in_UV;

out vec3 vs_Pos;
out vec3 vs_Nor;
out vec2 vs_UV;

uniform mat4 u_WV;
uniform mat4 u_WVP;

void main() {
    gl_Position = u_WVP * vec4(in_Pos, 1.0);
    vs_Pos = (u_WV * vec4(in_Pos, 1.0)).xyz;
    vs_Nor = mat3(u_WV) * in_Nor;
    vs_UV = in_UV;
}
)";

const char* kFragSrc = R"(#version 300 es
precision highp float;

in vec3 vs_Pos;
in vec3 vs_Nor;
in vec2 vs_UV;

out vec4 out_Color;

uniform float u_Alpha;
uniform vec3 u_Diffuse;
uniform vec3 u_Ambient;
uniform vec3 u_Specular;
uniform float u_SpecularPower;
uniform vec3 u_LightColor;
uniform vec3 u_LightDir;

uniform int u_TexMode;
uniform sampler2D u_Tex;
uniform vec4 u_TexMulFactor;
uniform vec4 u_TexAddFactor;

uniform int u_ToonTexMode;
uniform sampler2D u_ToonTex;
uniform vec4 u_ToonTexMulFactor;
uniform vec4 u_ToonTexAddFactor;

uniform int u_SphereTexMode;
uniform sampler2D u_SphereTex;
uniform vec4 u_SphereTexMulFactor;
uniform vec4 u_SphereTexAddFactor;

vec3 ComputeTexMulFactor(vec3 texColor, vec4 factor) {
    vec3 ret = texColor * factor.rgb;
    return mix(vec3(1.0, 1.0, 1.0), ret, factor.a);
}

vec3 ComputeTexAddFactor(vec3 texColor, vec4 factor) {
    vec3 ret = texColor + (texColor - vec3(1.0)) * factor.a;
    ret = clamp(ret, vec3(0.0), vec3(1.0)) + factor.rgb;
    return ret;
}

void main() {
    vec3 eyeDir = normalize(vs_Pos);
    vec3 lightDir = normalize(-u_LightDir);
    vec3 nor = normalize(vs_Nor);
    float ln = dot(nor, lightDir);
    ln = clamp(ln + 0.5, 0.0, 1.0);
    vec3 color = vec3(0.0);
    float alpha = u_Alpha;
    vec3 diffuseColor = u_Diffuse * u_LightColor;
    color = diffuseColor;
    color += u_Ambient;
    color = clamp(color, 0.0, 1.0);

    if (u_TexMode != 0) {
        vec4 texColor = texture(u_Tex, vs_UV);
        texColor.rgb = ComputeTexMulFactor(texColor.rgb, u_TexMulFactor);
        texColor.rgb = ComputeTexAddFactor(texColor.rgb, u_TexAddFactor);
        color *= texColor.rgb;
        if (u_TexMode == 2) {
            alpha *= texColor.a;
        }
    }
    if (alpha == 0.0) {
        discard;
    }

    if (u_SphereTexMode != 0) {
        vec2 spUV = vec2(0.0);
        spUV.x = nor.x * 0.5 + 0.5;
        spUV.y = 1.0 - (nor.y * 0.5 + 0.5);
        vec3 spColor = texture(u_SphereTex, spUV).rgb;
        spColor = ComputeTexMulFactor(spColor, u_SphereTexMulFactor);
        spColor = ComputeTexAddFactor(spColor, u_SphereTexAddFactor);
        if (u_SphereTexMode == 1) {
            color *= spColor;
        } else if (u_SphereTexMode == 2) {
            color += spColor;
        }
    }

    if (u_ToonTexMode != 0) {
        vec3 toonColor = texture(u_ToonTex, vec2(0.0, ln)).rgb;
        toonColor = ComputeTexMulFactor(toonColor, u_ToonTexMulFactor);
        toonColor = ComputeTexAddFactor(toonColor, u_ToonTexAddFactor);
        color *= toonColor;
    }

    vec3 specular = vec3(0.0);
    if (u_SpecularPower > 0.0) {
        vec3 halfVec = normalize(eyeDir + lightDir);
        vec3 specularColor = u_Specular * u_LightColor;
        specular += pow(max(0.0, dot(halfVec, nor)), u_SpecularPower) * specularColor;
    }
    color += specular;

    out_Color = vec4(color, alpha);
}
)";

// MMD edge/outline shader, ported from Saba's mmd_edge.{vert,frag}. Pushes each
// vertex outward along its screen-space normal by the material's edge size and
// fills with the flat edge color; drawn with front-face culling so the expanded
// back faces form a contour around the model — the classic MMD toon outline.
const char* kEdgeVertSrc = R"(#version 300 es
precision highp float;
layout(location = 0) in vec3 in_Pos;
layout(location = 1) in vec3 in_Nor;
uniform mat4 u_WV;
uniform mat4 u_WVP;
uniform vec2 u_ScreenSize;
uniform float u_EdgeSize;
void main() {
    vec3 nor = mat3(u_WV) * in_Nor;
    vec4 pos = u_WVP * vec4(in_Pos, 1.0);
    vec2 screenNor = normalize(vec2(nor));
    pos.xy += screenNor * (vec2(1.0) / (u_ScreenSize * 0.5)) * u_EdgeSize * pos.w;
    gl_Position = pos;
}
)";

const char* kEdgeFragSrc = R"(#version 300 es
precision highp float;
out vec4 out_Color;
uniform vec4 u_EdgeColor;
void main() { out_Color = u_EdgeColor; }
)";

std::string DirNameOf(const std::string& path) {
    auto pos = path.find_last_of("/\\");
    if (pos == std::string::npos) return std::string();
    return path.substr(0, pos + 1); // keep trailing slash
}

} // namespace

MmdRenderer::MmdRenderer() = default;

MmdRenderer::~MmdRenderer() {
    destroy();
}

bool MmdRenderer::initGl() {
    m_program = BuildProgram(kVertSrc, kFragSrc);
    if (m_program == 0) {
        MMDWALL_LOGE("MmdRenderer: MMD shader build failed");
        return false;
    }
    m_uWV = glGetUniformLocation(m_program, "u_WV");
    m_uWVP = glGetUniformLocation(m_program, "u_WVP");
    m_uAlpha = glGetUniformLocation(m_program, "u_Alpha");
    m_uDiffuse = glGetUniformLocation(m_program, "u_Diffuse");
    m_uAmbient = glGetUniformLocation(m_program, "u_Ambient");
    m_uSpecular = glGetUniformLocation(m_program, "u_Specular");
    m_uSpecularPower = glGetUniformLocation(m_program, "u_SpecularPower");
    m_uLightColor = glGetUniformLocation(m_program, "u_LightColor");
    m_uLightDir = glGetUniformLocation(m_program, "u_LightDir");
    m_uTexMode = glGetUniformLocation(m_program, "u_TexMode");
    m_uTex = glGetUniformLocation(m_program, "u_Tex");
    m_uTexMulFactor = glGetUniformLocation(m_program, "u_TexMulFactor");
    m_uTexAddFactor = glGetUniformLocation(m_program, "u_TexAddFactor");
    m_uToonTexMode = glGetUniformLocation(m_program, "u_ToonTexMode");
    m_uToonTex = glGetUniformLocation(m_program, "u_ToonTex");
    m_uToonTexMulFactor = glGetUniformLocation(m_program, "u_ToonTexMulFactor");
    m_uToonTexAddFactor = glGetUniformLocation(m_program, "u_ToonTexAddFactor");
    m_uSphereTexMode = glGetUniformLocation(m_program, "u_SphereTexMode");
    m_uSphereTex = glGetUniformLocation(m_program, "u_SphereTex");
    m_uSphereTexMulFactor = glGetUniformLocation(m_program, "u_SphereTexMulFactor");
    m_uSphereTexAddFactor = glGetUniformLocation(m_program, "u_SphereTexAddFactor");

    // Edge/outline program.
    m_edgeProgram = BuildProgram(kEdgeVertSrc, kEdgeFragSrc);
    if (m_edgeProgram == 0) {
        MMDWALL_LOGE("MmdRenderer: edge shader build failed");
        return false;
    }
    m_eWV = glGetUniformLocation(m_edgeProgram, "u_WV");
    m_eWVP = glGetUniformLocation(m_edgeProgram, "u_WVP");
    m_eScreenSize = glGetUniformLocation(m_edgeProgram, "u_ScreenSize");
    m_eEdgeSize = glGetUniformLocation(m_edgeProgram, "u_EdgeSize");
    m_eEdgeColor = glGetUniformLocation(m_edgeProgram, "u_EdgeColor");

    glEnable(GL_CULL_FACE);
    glCullFace(GL_BACK);
    return true;
}

void MmdRenderer::resize(int w, int h) {
    // Keep the last good dimensions if called with a not-yet-sized (0) surface.
    if (w > 0) m_surfaceW = w;
    if (h > 0) m_surfaceH = h;
    if (m_surfaceW <= 0) m_surfaceW = 1;
    if (m_surfaceH <= 0) m_surfaceH = 1;
    // Only set the viewport for a real size. A 0-sized resize (surfaceFrame not
    // ready yet) must NOT clamp the viewport to 1x1 — leaving the EGL default
    // (full surface) keeps rendering correct until the real size arrives.
    if (w > 0 && h > 0) {
        glViewport(0, 0, w, h);
    }
}

GLuint MmdRenderer::placeholderTexture() {
    if (m_placeholderTex != 0) return m_placeholderTex;
    const uint8_t magenta[4] = {255, 0, 255, 255};
    glGenTextures(1, &m_placeholderTex);
    glBindTexture(GL_TEXTURE_2D, m_placeholderTex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glPixelStorei(GL_UNPACK_ALIGNMENT, 1);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 1, 1, 0, GL_RGBA, GL_UNSIGNED_BYTE, magenta);
    glBindTexture(GL_TEXTURE_2D, 0);
    return m_placeholderTex;
}

GLuint MmdRenderer::defaultToonTexture() {
    if (m_defaultToonTex != 0) return m_defaultToonTex;
    // Hard 2-tone cel ramp: shadow shade (v=0) then a sharp step to full bright
    // (v=1). NEAREST filtering keeps the boundary crisp, giving an anime/cel
    // light-shadow split instead of a soft gradient. The shader samples at
    // (0, ln) where ln is the clamped half-Lambert term (ln≈1 lit, ≈0 shadow).
    const uint8_t shadow = 153; // ~0.60 — shadowed areas keep their color, darkened
    const uint8_t lit = 255;
    const uint8_t ramp[2 * 4] = {
        shadow, shadow, shadow, 255,   // v=0 → shadow
        lit,    lit,    lit,    255,    // v=1 → lit
    };
    glGenTextures(1, &m_defaultToonTex);
    glBindTexture(GL_TEXTURE_2D, m_defaultToonTex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glPixelStorei(GL_UNPACK_ALIGNMENT, 1);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 1, 2, 0, GL_RGBA, GL_UNSIGNED_BYTE, ramp);
    glBindTexture(GL_TEXTURE_2D, 0);
    return m_defaultToonTex;
}

GLuint MmdRenderer::uploadTexture(const uint8_t* rgba, int w, int h, bool clampToEdge) {
    if (rgba == nullptr || w <= 0 || h <= 0) return 0;
    GLuint tex = 0;
    glGenTextures(1, &tex);
    glBindTexture(GL_TEXTURE_2D, tex);
    // Toon ramps (clampToEdge==true) use NEAREST so their light/shadow step stays
    // crisp — a hard 2-tone boundary gives the anime/cel look instead of a soft
    // gradient (doll-like). Color/sphere textures keep LINEAR.
    GLint filter = clampToEdge ? GL_NEAREST : GL_LINEAR;
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, filter);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, filter);
    GLint wrap = clampToEdge ? GL_CLAMP_TO_EDGE : GL_REPEAT;
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, wrap);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, wrap);
    glPixelStorei(GL_UNPACK_ALIGNMENT, 1);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, rgba);
    glBindTexture(GL_TEXTURE_2D, 0);
    return tex;
}

// ---------------------------------------------------------------------------
// Two-phase load: prepareModel (worker thread, no GL) + adoptModel (GL thread)
// ---------------------------------------------------------------------------

struct DecodedImage {
    int w = 0;
    int h = 0;
    std::vector<uint8_t> rgba;
};

// Index into PreparedModel::images, -1 = failed to decode / none.
struct PreparedMaterial {
    int texture = -1;
    int spTexture = -1;
    int toonTexture = -1;
    bool hasTexture = false;
    bool hasSpTexture = false;
    bool hasToonTexture = false;
    int spMode = 0;
};

struct PreparedModel {
    std::shared_ptr<saba::PMXModel> model;
    std::string dir;
    std::vector<DecodedImage> images;
    std::vector<PreparedMaterial> materials;
    std::unique_ptr<saba::VMDAnimation> anim;
    float maxFrame = 0.0f;
};

namespace {

// Decodes [path] once per distinct path (materials often share textures).
int decodeImage(PreparedModel& p, std::map<std::string, int>& cache, const std::string& path) {
    auto it = cache.find(path);
    if (it != cache.end()) return it->second;
    int w = 0, h = 0, comp = 0;
    // PMX UVs use the DirectX convention (V increases downward); OpenGL samples
    // with V upward. stb returns rows top-first, so we must flip vertically on
    // load to match — exactly what Saba's own loaders do. Without this, texture
    // atlases map to the wrong body parts (legs/belly etc. show wrong regions).
    // The per-thread variant keeps concurrent prepares independent.
    stbi_set_flip_vertically_on_load_thread(1);
    stbi_uc* pixels = stbi_load(path.c_str(), &w, &h, &comp, STBI_rgb_alpha);
    int index = -1;
    if (pixels == nullptr) {
        MMDWALL_LOGW("MmdRenderer: failed to load texture '%s' (%s)",
                     path.c_str(), stbi_failure_reason() ? stbi_failure_reason() : "?");
    } else {
        DecodedImage img;
        img.w = w;
        img.h = h;
        img.rgba.assign(pixels, pixels + static_cast<size_t>(w) * h * 4);
        stbi_image_free(pixels);
        p.images.push_back(std::move(img));
        index = static_cast<int>(p.images.size()) - 1;
    }
    cache[path] = index;
    return index;
}

} // namespace

PreparedModel* prepareModel(const char* pmxPath, const char* const* vmdPaths, int vmdCount,
                            int* modelRc, int* motionRc) {
    int dummyModel = 0, dummyMotion = 0;
    if (modelRc == nullptr) modelRc = &dummyModel;
    if (motionRc == nullptr) motionRc = &dummyMotion;
    *motionRc = 0;
    if (pmxPath == nullptr || pmxPath[0] == '\0') {
        MMDWALL_LOGE("prepareModel: null path");
        *modelRc = -1;
        *motionRc = -2;
        return nullptr;
    }
    std::unique_ptr<PreparedModel> p(new PreparedModel());
    std::string path(pmxPath);
    p->dir = DirNameOf(path);

    auto model = std::make_shared<saba::PMXModel>();
    // Saba's real API: bool Load(const std::string& filepath, const std::string& mmdDataDir).
    // mmdDataDir is where the shared "toon01.bmp".."toon10.bmp" live; we resolve
    // those from the model directory too (most distributions ship them alongside).
    if (!model->Load(path, p->dir)) {
        MMDWALL_LOGE("prepareModel: PMXModel::Load failed for '%s'", pmxPath);
        *modelRc = -3;
        *motionRc = -2;
        return nullptr;
    }
    model->InitializeAnimation();
    if (model->GetVertexCount() == 0) {
        MMDWALL_LOGE("prepareModel: model has no vertices");
        *modelRc = -4;
        *motionRc = -2;
        return nullptr;
    }
    const size_t idxElemSize = model->GetIndexElementSize();
    if (idxElemSize != 1 && idxElemSize != 2 && idxElemSize != 4) {
        MMDWALL_LOGE("prepareModel: unexpected index element size %zu", idxElemSize);
        *modelRc = -5;
        *motionRc = -2;
        return nullptr;
    }

    // --- Per-material textures (decoded here, uploaded by adoptModel) -------
    // Saba resolves material texture paths against mmdDataDir during Load(), so
    // mat.m_texture is typically already absolute. Prepend the model dir only for
    // a relative path; never double-prepend an absolute one.
    auto resolveTexPath = [&](const std::string& t) -> std::string {
        if (!t.empty() && t[0] == '/') return t;       // already absolute
        return p->dir + t;                              // relative -> model dir
    };
    std::map<std::string, int> cache;
    const size_t matCount = model->GetMaterialCount();
    const saba::MMDMaterial* materials = model->GetMaterials();
    p->materials.resize(matCount);
    for (size_t i = 0; i < matCount; ++i) {
        const saba::MMDMaterial& mat = materials[i];
        PreparedMaterial& pm = p->materials[i];
        if (!mat.m_texture.empty()) {
            pm.texture = decodeImage(*p, cache, resolveTexPath(mat.m_texture));
            pm.hasTexture = true;
        }
        if (!mat.m_spTexture.empty()) {
            pm.spTexture = decodeImage(*p, cache, resolveTexPath(mat.m_spTexture));
            pm.hasSpTexture = pm.spTexture >= 0;
        }
        switch (mat.m_spTextureMode) {
            case saba::MMDMaterial::SphereTextureMode::Mul: pm.spMode = 1; break;
            case saba::MMDMaterial::SphereTextureMode::Add: pm.spMode = 2; break;
            default: pm.spMode = 0; break;
        }
        if (!mat.m_toonTexture.empty()) {
            pm.toonTexture = decodeImage(*p, cache, resolveTexPath(mat.m_toonTexture));
            pm.hasToonTexture = true;
        }
    }

    // --- Idle motions: one VMDAnimation; Saba's Add() merges each file ------
    if (vmdPaths != nullptr && vmdCount > 0) {
        auto anim = std::make_unique<saba::VMDAnimation>();
        if (!anim->Create(model)) {
            MMDWALL_LOGE("prepareModel: VMDAnimation::Create failed");
            *motionRc = -4;
        } else {
            int loaded = 0;
            for (int i = 0; i < vmdCount; ++i) {
                const char* vmdPath = vmdPaths[i];
                if (vmdPath == nullptr) continue;
                saba::VMDFile vmdFile;
                if (!saba::ReadVMDFile(&vmdFile, vmdPath)) {
                    MMDWALL_LOGE("prepareModel: ReadVMDFile failed for '%s' -- skipping", vmdPath);
                    continue;
                }
                if (!anim->Add(vmdFile)) {
                    MMDWALL_LOGE("prepareModel: VMDAnimation::Add failed for '%s' -- skipping", vmdPath);
                    continue;
                }
                ++loaded;
            }
            if (loaded == 0) {
                MMDWALL_LOGE("prepareModel: no VMD could be applied (0/%d)", vmdCount);
                *motionRc = -3;
            } else {
                const int32_t maxKey = anim->GetMaxKeyTime();
                if (maxKey <= 0) MMDWALL_LOGW("prepareModel: merged motion has no keys, will be static");
                p->maxFrame = static_cast<float>(maxKey > 0 ? maxKey : 1);
                p->anim = std::move(anim);
                *motionRc = loaded >= vmdCount ? 0 : loaded;
            }
        }
    }

    p->model = model;
    *modelRc = 0;
    MMDWALL_LOGI("prepareModel: '%s' (%zu verts, %zu materials, %zu images)",
                 pmxPath, model->GetVertexCount(), matCount, p->images.size());
    return p.release();
}

void freePreparedModel(PreparedModel* p) {
    if (p == nullptr) return;
    p->anim.reset(); // holds a shared_ptr to the model
    delete p;
}

void MmdRenderer::unloadModel() {
    releaseModelGl();
    resetActionAndOverrides();
    m_vmdAnim.reset();
    m_maxFrame = 0.0f;
    m_model.reset();
    m_materialTextures.clear();
}

int MmdRenderer::adoptModel(PreparedModel* prepared) {
    std::unique_ptr<PreparedModel, void (*)(PreparedModel*)> p(prepared, freePreparedModel);
    if (p == nullptr || p->model == nullptr) {
        MMDWALL_LOGE("adoptModel: nothing prepared");
        return -1;
    }
    if (m_program == 0) {
        MMDWALL_LOGE("adoptModel: called before initGl");
        return -2;
    }

    // Drop any previously loaded model + its GL objects, and any animation.
    unloadModel();

    std::shared_ptr<saba::PMXModel> model = p->model;
    m_modelDir = p->dir;
    // Reset elapsed tracker so the first physics step delta is 0, not the wall
    // clock time since process start.
    m_lastElapsed = 0.0;

    const size_t vtxCount = model->GetVertexCount();

    // --- Build GL geometry buffers ---------------------------------------
    glGenVertexArrays(1, &m_vao);
    glBindVertexArray(m_vao);

    // Positions / normals / UVs are uploaded as DYNAMIC because renderFrame
    // re-uploads the skinned (updated) values each frame via glBufferSubData.
    glGenBuffers(1, &m_posVbo);
    glBindBuffer(GL_ARRAY_BUFFER, m_posVbo);
    glBufferData(GL_ARRAY_BUFFER, vtxCount * sizeof(glm::vec3),
                 model->GetUpdatePositions(), GL_DYNAMIC_DRAW);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 3, GL_FLOAT, GL_FALSE, sizeof(glm::vec3), nullptr);

    glGenBuffers(1, &m_norVbo);
    glBindBuffer(GL_ARRAY_BUFFER, m_norVbo);
    glBufferData(GL_ARRAY_BUFFER, vtxCount * sizeof(glm::vec3),
                 model->GetUpdateNormals(), GL_DYNAMIC_DRAW);
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 3, GL_FLOAT, GL_FALSE, sizeof(glm::vec3), nullptr);

    glGenBuffers(1, &m_uvVbo);
    glBindBuffer(GL_ARRAY_BUFFER, m_uvVbo);
    glBufferData(GL_ARRAY_BUFFER, vtxCount * sizeof(glm::vec2),
                 model->GetUpdateUVs(), GL_DYNAMIC_DRAW);
    glEnableVertexAttribArray(2);
    glVertexAttribPointer(2, 2, GL_FLOAT, GL_FALSE, sizeof(glm::vec2), nullptr);

    // Index buffer. Saba stores indices as raw bytes; element size is 1/2/4
    // (checked by prepareModel).
    const size_t idxCount = model->GetIndexCount();
    const size_t idxElemSize = model->GetIndexElementSize();
    m_indexType = idxElemSize == 1 ? GL_UNSIGNED_BYTE : idxElemSize == 2 ? GL_UNSIGNED_SHORT : GL_UNSIGNED_INT;
    glGenBuffers(1, &m_ibo);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, m_ibo);
    glBufferData(GL_ELEMENT_ARRAY_BUFFER, idxCount * idxElemSize,
                 model->GetIndices(), GL_STATIC_DRAW);

    glBindVertexArray(0);
    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);

    m_vertexCount = static_cast<GLsizei>(vtxCount);

    // --- Per-material textures (one GL texture per decoded image) ---------
    std::vector<GLuint> uploaded(p->images.size(), 0);
    std::vector<GLuint> uploadedClamp(p->images.size(), 0);
    auto texFor = [&](int index, bool clamp) -> GLuint {
        if (index < 0) return 0;
        std::vector<GLuint>& slot = clamp ? uploadedClamp : uploaded;
        if (slot[index] == 0) {
            const DecodedImage& img = p->images[index];
            slot[index] = uploadTexture(img.rgba.data(), img.w, img.h, clamp);
        }
        return slot[index];
    };
    m_materialTextures.resize(p->materials.size());
    for (size_t i = 0; i < p->materials.size(); ++i) {
        const PreparedMaterial& pm = p->materials[i];
        MaterialTextures& mt = m_materialTextures[i];
        if (pm.hasTexture) {
            GLuint t = texFor(pm.texture, false);
            if (t == 0) t = placeholderTexture();
            mt.texture = t;
            mt.hasTexture = true;
        }
        if (pm.hasSpTexture) {
            // Sphere maps multiply/add into the color; a magenta placeholder would
            // wreck the shading, so just disable the sphere map if it can't load.
            GLuint t = texFor(pm.spTexture, false);
            if (t != 0) {
                mt.spTexture = t;
                mt.hasSpTexture = true;
            }
        }
        mt.spMode = pm.spMode;
        if (pm.hasToonTexture) {
            // Toon ramps are sampled by lighting term; clamp so the edges hold.
            // Shared MMD toons (toon01.bmp..toon10.bmp) aren't shipped with most
            // models; on failure use a neutral ramp instead of magenta so the
            // model isn't tinted.
            GLuint t = texFor(pm.toonTexture, true);
            if (t == 0) t = defaultToonTexture();
            mt.toonTexture = t;
            mt.hasToonTexture = true;
        }
    }
    // Several materials may share one texture: remember each GL name once so
    // releaseModelGl() deletes it exactly once.
    m_ownedTextures.clear();
    for (GLuint t : uploaded) if (t != 0) m_ownedTextures.push_back(t);
    for (GLuint t : uploadedClamp) if (t != 0) m_ownedTextures.push_back(t);

    m_model = model;
    m_vmdAnim = std::move(p->anim);
    m_maxFrame = p->maxFrame;
    MMDWALL_LOGI("adoptModel: %zu verts, %zu indices, %zu materials",
                 vtxCount, idxCount, m_materialTextures.size());
    return 0;
}

void MmdRenderer::setMorphOverride(const std::string& name, float weight, float fadeSeconds) {
    if (name.empty() || !std::isfinite(weight)) return;
    m_morphOverrides.set(name, weight, m_clock, fadeSeconds);
}

void MmdRenderer::clearMorphOverrides(float fadeSeconds) {
    m_morphOverrides.clear(m_clock, fadeSeconds);
}

int MmdRenderer::playAction(const char* vmdPath, float fadeSeconds) {
    if (vmdPath == nullptr || vmdPath[0] == '\0') {
        MMDWALL_LOGE("playAction: null/empty path");
        return -1;
    }
    if (m_model == nullptr) {
        MMDWALL_LOGE("playAction: no model loaded");
        return -2;
    }
    saba::VMDFile vmdFile;
    if (!saba::ReadVMDFile(&vmdFile, vmdPath)) {
        MMDWALL_LOGE("playAction: ReadVMDFile failed for '%s'", vmdPath);
        return -3;
    }
    auto anim = std::make_unique<saba::VMDAnimation>();
    if (!anim->Create(m_model) || !anim->Add(vmdFile)) {
        MMDWALL_LOGE("playAction: VMDAnimation::Create/Add failed for '%s'", vmdPath);
        return -4;
    }
    const int32_t maxKey = anim->GetMaxKeyTime();
    if (maxKey <= 0) {
        MMDWALL_LOGE("playAction: '%s' has no length (max key %d)", vmdPath, maxKey);
        return -5;
    }
    // Replacing a running action: keep it as the outgoing one so it fades out
    // from its current (last rendered) weight instead of snapping to idle. An
    // action that never got a frame (start still pending) contributed nothing
    // and is simply replaced, keeping any outgoing one as is. Otherwise any
    // older outgoing action is dropped (a third call within one fade -> small,
    // accepted pop of that already-fading one).
    if (m_actionAnim != nullptr && !m_actionStartPending) {
        m_outgoingAnim.reset();
        const double tOld = m_clock - m_actionStart;
        const float w0 = actionWeight(tOld, m_actionDuration, m_actionFade);
        if (w0 > 0.0f) {
            m_outgoingAnim = std::move(m_actionAnim);
            m_outgoingStart = m_actionStart;
            m_outgoingDuration = m_actionDuration;
            m_outgoingW0 = w0;
        }
    } else if (m_actionAnim == nullptr && m_outgoingAnim != nullptr) {
        // The previous incoming action already ended (shorter than its fade)
        // while this one is still fading out: continue from its current weight
        // since m_swapTime is re-latched for the new action.
        m_outgoingW0 = outgoingActionWeight(m_outgoingW0, m_clock - m_swapTime, m_actionFade);
    }
    m_actionAnim = std::move(anim);
    m_actionDuration = static_cast<double>(maxKey) / 30.0;
    m_actionFade = fadeSeconds > 0.0f ? static_cast<double>(fadeSeconds) : 0.0;
    m_actionStartPending = true;
    MMDWALL_LOGI("playAction: '%s' (%.2fs, fade %.2fs)", vmdPath, m_actionDuration, m_actionFade);
    return 0;
}

void MmdRenderer::resetAnimationPose() {
    auto* nodes = m_model->GetNodeManager();
    for (size_t i = 0; i < nodes->GetNodeCount(); ++i) {
        saba::MMDNode* n = nodes->GetMMDNode(i);
        n->SetAnimationTranslate(glm::vec3(0.0f));
        n->SetAnimationRotate(glm::quat(1.0f, 0.0f, 0.0f, 0.0f));
    }
    auto* morphs = m_model->GetMorphManager();
    for (size_t i = 0; i < morphs->GetMorphCount(); ++i) {
        morphs->GetMorph(i)->SetWeight(0.0f);
    }
    auto* iks = m_model->GetIKManager();
    for (size_t i = 0; i < iks->GetIKSolverCount(); ++i) {
        iks->GetMMDIKSolver(i)->Enable(true);
    }
}

void MmdRenderer::resetActionAndOverrides() {
    m_actionAnim.reset();
    m_actionDuration = 0.0;
    m_actionFade = 0.0;
    m_actionStart = 0.0;
    m_actionStartPending = false;
    m_outgoingAnim.reset();
    m_outgoingStart = 0.0;
    m_outgoingDuration = 0.0;
    m_outgoingW0 = 0.0f;
    m_swapTime = 0.0;
    m_morphOverrides = MorphOverrides();
}

void MmdRenderer::resetFrameClock() {
    m_resetFrameClock.store(true, std::memory_order_release);
}

void MmdRenderer::setTransform(float x, float y, float scale, float rotYDeg,
                               float landscapeOffsetX, float landscapeOffsetY) {
    m_transX = x;
    m_transY = y;
    m_scale = (scale > 0.0f) ? scale : 1.0f;
    m_rotYDeg = rotYDeg;
    m_landscapeOffsetX = landscapeOffsetX;
    m_landscapeOffsetY = landscapeOffsetY;
}

void MmdRenderer::uploadVertices() {
    if (m_model == nullptr || m_vao == 0) return;
    const size_t vtxCount = m_model->GetVertexCount();
    glBindBuffer(GL_ARRAY_BUFFER, m_posVbo);
    glBufferSubData(GL_ARRAY_BUFFER, 0, vtxCount * sizeof(glm::vec3),
                    m_model->GetUpdatePositions());
    glBindBuffer(GL_ARRAY_BUFFER, m_norVbo);
    glBufferSubData(GL_ARRAY_BUFFER, 0, vtxCount * sizeof(glm::vec3),
                    m_model->GetUpdateNormals());
    glBindBuffer(GL_ARRAY_BUFFER, m_uvVbo);
    glBufferSubData(GL_ARRAY_BUFFER, 0, vtxCount * sizeof(glm::vec2),
                    m_model->GetUpdateUVs());
    glBindBuffer(GL_ARRAY_BUFFER, 0);
}

void MmdRenderer::computeMatrices(float outWV[16], float outWVP[16]) const {
    // MMD models are authored in a left-handed, Y-up space, roughly 20 units
    // tall, centered on the origin near the feet. We frame them with a simple
    // fixed camera and a perspective projection.
    float aspect = static_cast<float>(m_surfaceW) / static_cast<float>(m_surfaceH);

    // Camera looking at mid-body height down the +Z axis.
    // The camera distance (35 units) and FOV (30 deg) determine how much
    // world space a unit of NDC offset corresponds to.
    //
    // Transform conventions (units chosen so sliders are intuitive):
    //   x, y : NDC-like offsets in [-1, 1]; x=+1 moves the model to the right
    //          screen edge, x=-1 to the left. y=+1 moves it to the top screen
    //          edge, y=-1 to the bottom. Implemented by scaling to world-space:
    //            worldX = x * aspect * halfHeight
    //            worldY = y * halfHeight
    //          where halfHeight = camDist * tan(fovY/2).
    //   scale: uniform scale multiplier applied to model geometry in world space;
    //          1.0 is the default (no change), 0.1 is very small, 3.0 is large.
    //   rotYDeg: right-hand rotation about the world Y axis, in degrees [0, 360).
    //
    // Model matrix order (applied right-to-left as glm post-multiplies):
    //   1. scale (in model space)
    //   2. rotate about Y
    //   3. translate by (worldX, worldY, 0) to place the pivot in world space
    // The background quad is unaffected (BackgroundQuad uses its own program).
    static constexpr float kCamDist = 35.0f;
    static constexpr float kFovYRad = glm::radians(30.0f);
    const float halfHeight = kCamDist * std::tan(kFovYRad * 0.5f);

    // In landscape (wide/tablet) orientation, add the landscape-only offset on
    // top of the base position so the model can be repositioned for wide screens
    // without disturbing the portrait layout.
    const bool landscape = m_surfaceW > m_surfaceH;
    const float effX = m_transX + (landscape ? m_landscapeOffsetX : 0.0f);
    const float effY = m_transY + (landscape ? m_landscapeOffsetY : 0.0f);

    const float worldX = effX * aspect * halfHeight;
    const float worldY = effY * halfHeight;

    glm::mat4 world(1.0f);
    world = glm::translate(world, glm::vec3(worldX, worldY, 0.0f));
    world = glm::rotate(world, glm::radians(m_rotYDeg), glm::vec3(0.0f, 1.0f, 0.0f));
    world = glm::scale(world, glm::vec3(m_scale));

    glm::vec3 eye(0.0f, 10.0f, kCamDist);
    glm::vec3 center(0.0f, 10.0f, 0.0f);
    glm::vec3 up(0.0f, 1.0f, 0.0f);
    glm::mat4 view = glm::lookAt(eye, center, up);

    glm::mat4 proj = glm::perspective(kFovYRad, aspect, 1.0f, 1000.0f);

    glm::mat4 wv = view * world;
    glm::mat4 wvp = proj * wv;

    std::memcpy(outWV, glm::value_ptr(wv), 16 * sizeof(float));
    std::memcpy(outWVP, glm::value_ptr(wvp), 16 * sizeof(float));
}

void MmdRenderer::renderFrame(double elapsedSeconds) {
    // Clear to fully transparent: the background is the GTK widget below.
    glClearColor(0.0f, 0.0f, 0.0f, 0.0f);
    glClear(GL_COLOR_BUFFER_BIT);

    if (m_model == nullptr || m_program == 0 || m_vao == 0) {
        return;
    }

    // Animation update. When a VMD motion is loaded, evaluate it at the looped
    // frame derived from elapsedSeconds. Otherwise fall back to the bind-pose
    // path (no Evaluate call -- bones rest in their default pose).
    //
    // VMD frame rate is 30 fps; fmod wraps to [0, m_maxFrame) for seamless
    // looping. m_maxFrame is guarded > 0 in loadMotions.
    //
    // Saba animation sequence (real API, confirmed from GLMMDModel.cpp):
    //   BeginAnimation
    //   [VMDAnimation::Evaluate(frame)]   <- only when motion is loaded
    //   UpdateMorphAnimation
    //   UpdateNodeAnimation(false)         <- before physics
    //   [physics step]                     <- Task 3.2; skipped here
    //   UpdateNodeAnimation(true)          <- after physics
    //   Update                             <- skins vertices
    //   EndAnimation
    m_clock = elapsedSeconds;
    m_model->BeginAnimation();
    // Saba's Evaluate() only writes the bones/morphs a VMD keys, and node
    // animation TRS persist across frames. Start every frame from the neutral
    // pose so bones keyed only by a (finished) action don't keep stale values
    // and the action blend below has a clean idle-only base.
    resetAnimationPose();
    if (m_vmdAnim != nullptr) {
        const float frame = std::fmod(
            static_cast<float>(elapsedSeconds) * 30.0f, m_maxFrame);
        m_vmdAnim->Evaluate(frame);
    }

    // One-shot action crossfade (Task 3). The idle pose just evaluated is saved
    // as Saba's "base animation"; Evaluate(t, w) then sets every bone the action
    // keys to slerp/mix(base, action, w) (morphs: mix; IK enable: base while
    // w < 1). Bones/morphs the action doesn't key keep the idle value.
    if (m_actionAnim != nullptr && m_actionStartPending) {
        m_actionStart = elapsedSeconds;
        m_swapTime = elapsedSeconds;
        m_actionStartPending = false;
    }
    // (1) A replaced action fades out from its swap-time weight over the new
    // action's fade, on its own timeline, layered over idle.
    if (m_outgoingAnim != nullptr) {
        const double tOld = elapsedSeconds - m_outgoingStart;
        const float w = outgoingActionWeight(
            m_outgoingW0, elapsedSeconds - m_swapTime, m_actionFade);
        if (w <= 0.0f || tOld >= m_outgoingDuration || tOld < 0.0) {
            m_outgoingAnim.reset();
        } else {
            m_model->SaveBaseAnimation();
            m_outgoingAnim->Evaluate(static_cast<float>(tOld * 30.0), w);
        }
    }
    // (2) The current action fades in over whatever pose (1) produced.
    if (m_actionAnim != nullptr) {
        const double t = elapsedSeconds - m_actionStart;
        if (t >= m_actionDuration || t < 0.0) {
            // Finished (or the clock went backwards, e.g. a renderer clock
            // reset): drop the action and continue with idle only.
            m_actionAnim.reset();
        } else {
            const float w = actionWeight(t, m_actionDuration, m_actionFade);
            m_model->SaveBaseAnimation();
            m_actionAnim->Evaluate(static_cast<float>(t * 30.0), w);
        }
    }

    // Expression overrides win over whatever the VMDs produced.
    {
        auto* morphMan = m_model->GetMorphManager();
        m_morphOverrides.forEachActive(elapsedSeconds,
            [morphMan](const std::string& name, float value) {
                saba::MMDMorph* morph = morphMan->GetMorph(name);
                if (morph != nullptr) morph->SetWeight(value); // unknown: ignored
            });
    }
    m_model->UpdateMorphAnimation();
    m_model->UpdateNodeAnimation(false);   // before physics

    // --- Task 3.2: Bullet physics fixed timestep ----------------------------
    // Compute per-frame delta, clamped to avoid huge leaps after a pause (e.g.
    // when the wallpaper is off-screen and resumed). The clamp of 1/15 s means
    // at worst one "slow" step before catching up; the sim won't explode.
    // m_lastElapsed is reset on model/motion (re)load so the very first frame
    // always gets dt==0, which is safe -- UpdatePhysicsAnimation(0) is a no-op.
    //
    // Task 5.3: on resume from invisible, resetFrameClock() sets m_resetFrameClock.
    // When the flag is set, we snap m_lastElapsed to elapsedSeconds and use dt=0
    // so the first resumed frame doesn't take a maxed-out physics step.
    {
        if (m_resetFrameClock.load(std::memory_order_acquire)) {
            m_lastElapsed = elapsedSeconds;
            m_resetFrameClock.store(false, std::memory_order_release);
        }
        double dt = elapsedSeconds - m_lastElapsed;
        m_lastElapsed = elapsedSeconds;
        if (dt < 0.0) dt = 0.0;
        if (dt > 1.0 / 15.0) dt = 1.0 / 15.0;  // cap at ~67 ms (backstop kept)
        m_model->UpdatePhysicsAnimation(static_cast<float>(dt));
    }

    m_model->UpdateNodeAnimation(true);    // after physics
    m_model->Update();
    m_model->EndAnimation();

    uploadVertices();

    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LEQUAL);
    glClear(GL_DEPTH_BUFFER_BIT);

    // Honor per-material alpha. (No transparency sorting yet -- acceptable for
    // the static bind-pose preview; revisit if sorting artifacts appear.)
    // GTK composites the GL area as premultiplied RGBA: colour is blended as
    // usual (which yields premultiplied values over the transparent clear) and
    // alpha accumulates with "over".
    glEnable(GL_BLEND);
    glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ONE, GL_ONE_MINUS_SRC_ALPHA);

    glUseProgram(m_program);

    float wv[16], wvp[16];
    computeMatrices(wv, wvp);
    glUniformMatrix4fv(m_uWV, 1, GL_FALSE, wv);
    glUniformMatrix4fv(m_uWVP, 1, GL_FALSE, wvp);

    // Fixed directional light (matches the viewer's defaults closely enough).
    glUniform3f(m_uLightColor, 1.0f, 1.0f, 1.0f);
    glUniform3f(m_uLightDir, -0.5f, -1.0f, -0.5f);

    // Texture unit assignments.
    glUniform1i(m_uTex, 0);
    glUniform1i(m_uSphereTex, 1);
    glUniform1i(m_uToonTex, 2);

    glBindVertexArray(m_vao);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, m_ibo);

    const size_t subMeshCount = m_model->GetSubMeshCount();
    const saba::MMDSubMesh* subMeshes = m_model->GetSubMeshes();
    const saba::MMDMaterial* materials = m_model->GetMaterials();
    const size_t idxElemSize = m_model->GetIndexElementSize();

    for (size_t i = 0; i < subMeshCount; ++i) {
        const saba::MMDSubMesh& sm = subMeshes[i];
        if (sm.m_materialID < 0 ||
            static_cast<size_t>(sm.m_materialID) >= m_materialTextures.size()) {
            continue;
        }
        const saba::MMDMaterial& mat = materials[sm.m_materialID];
        const MaterialTextures& mt = m_materialTextures[sm.m_materialID];

        glUniform1f(m_uAlpha, mat.m_alpha);
        glUniform3fv(m_uDiffuse, 1, glm::value_ptr(mat.m_diffuse));
        glUniform3fv(m_uAmbient, 1, glm::value_ptr(mat.m_ambient));
        glUniform3fv(m_uSpecular, 1, glm::value_ptr(mat.m_specular));
        glUniform1f(m_uSpecularPower, mat.m_specularPower);

        // Base texture.
        if (mt.hasTexture) {
            // Mode 2 == use texture alpha; we use it whenever a texture exists.
            glUniform1i(m_uTexMode, 2);
            glActiveTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D, mt.texture);
            glUniform4fv(m_uTexMulFactor, 1, glm::value_ptr(mat.m_textureMulFactor));
            glUniform4fv(m_uTexAddFactor, 1, glm::value_ptr(mat.m_textureAddFactor));
        } else {
            glUniform1i(m_uTexMode, 0);
        }

        // Sphere map. Skipped entirely when disabled (default): additive (SPA)
        // sphere maps lift blacks to gray and add sheen patterns in this basic
        // toon renderer, which looks wrong for MME-oriented models.
        if (m_sphereEnabled && mt.hasSpTexture && mt.spMode != 0) {
            glUniform1i(m_uSphereTexMode, mt.spMode);
            glActiveTexture(GL_TEXTURE1);
            glBindTexture(GL_TEXTURE_2D, mt.spTexture);
            glUniform4fv(m_uSphereTexMulFactor, 1, glm::value_ptr(mat.m_spTextureMulFactor));
            glUniform4fv(m_uSphereTexAddFactor, 1, glm::value_ptr(mat.m_spTextureAddFactor));
        } else {
            glUniform1i(m_uSphereTexMode, 0);
        }

        // Toon ramp.
        if (mt.hasToonTexture) {
            glUniform1i(m_uToonTexMode, 1);
            glActiveTexture(GL_TEXTURE2);
            glBindTexture(GL_TEXTURE_2D, mt.toonTexture);
            glUniform4fv(m_uToonTexMulFactor, 1, glm::value_ptr(mat.m_toonTextureMulFactor));
            glUniform4fv(m_uToonTexAddFactor, 1, glm::value_ptr(mat.m_toonTextureAddFactor));
        } else {
            glUniform1i(m_uToonTexMode, 0);
        }

        // Double-sided materials disable back-face culling for this submesh.
        if (mat.m_bothFace) {
            glDisable(GL_CULL_FACE);
        } else {
            glEnable(GL_CULL_FACE);
        }

        const uintptr_t byteOffset =
            static_cast<uintptr_t>(sm.m_beginIndex) * idxElemSize;
        glDrawElements(GL_TRIANGLES, sm.m_vertexCount, m_indexType,
                       reinterpret_cast<const void*>(byteOffset));
    }

    // --- Edge / outline pass (MMD toon contour) -----------------------------
    // Expand each edge-flagged submesh outward along its screen-space normal and
    // fill with the material's edge color, culling FRONT faces so only the
    // expanded silhouette shows around the model. This gives the anime/cel look.
    if (m_edgeProgram != 0) {
        glUseProgram(m_edgeProgram);
        glUniformMatrix4fv(m_eWV, 1, GL_FALSE, wv);
        glUniformMatrix4fv(m_eWVP, 1, GL_FALSE, wvp);
        glUniform2f(m_eScreenSize, static_cast<float>(m_surfaceW),
                    static_cast<float>(m_surfaceH));
        glEnable(GL_DEPTH_TEST);
        glDepthFunc(GL_LEQUAL);
        glEnable(GL_CULL_FACE);
        glCullFace(GL_FRONT);
        for (size_t i = 0; i < subMeshCount; ++i) {
            const saba::MMDSubMesh& sm = subMeshes[i];
            if (sm.m_materialID < 0 ||
                static_cast<size_t>(sm.m_materialID) >= m_materialTextures.size()) {
                continue;
            }
            const saba::MMDMaterial& mat = materials[sm.m_materialID];
            if (mat.m_edgeFlag == 0 || mat.m_edgeSize <= 0.0f) continue;
            glUniform1f(m_eEdgeSize, mat.m_edgeSize);
            glUniform4fv(m_eEdgeColor, 1, glm::value_ptr(mat.m_edgeColor));
            const uintptr_t byteOffset =
                static_cast<uintptr_t>(sm.m_beginIndex) * idxElemSize;
            glDrawElements(GL_TRIANGLES, sm.m_vertexCount, m_indexType,
                           reinterpret_cast<const void*>(byteOffset));
        }
        glCullFace(GL_BACK);
    }

    glBindVertexArray(0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    glUseProgram(0);
    glEnable(GL_CULL_FACE);
    glDisable(GL_BLEND);
}

void MmdRenderer::releaseModelGl() {
    // Delete the model's own textures (the shared placeholder / default toon
    // are freed in destroy()).
    for (GLuint t : m_ownedTextures) glDeleteTextures(1, &t);
    m_ownedTextures.clear();
    m_materialTextures.clear();

    if (m_ibo != 0) { glDeleteBuffers(1, &m_ibo); m_ibo = 0; }
    if (m_posVbo != 0) { glDeleteBuffers(1, &m_posVbo); m_posVbo = 0; }
    if (m_norVbo != 0) { glDeleteBuffers(1, &m_norVbo); m_norVbo = 0; }
    if (m_uvVbo != 0) { glDeleteBuffers(1, &m_uvVbo); m_uvVbo = 0; }
    if (m_vao != 0) { glDeleteVertexArrays(1, &m_vao); m_vao = 0; }
    m_vertexCount = 0;
}

void MmdRenderer::destroy() {
    // Release VMD animations before the model (they hold a shared_ptr to m_model).
    resetActionAndOverrides();
    m_vmdAnim.reset();
    m_maxFrame = 0.0f;
    releaseModelGl();
    m_model.reset();
    if (m_placeholderTex != 0) { glDeleteTextures(1, &m_placeholderTex); m_placeholderTex = 0; }
    if (m_defaultToonTex != 0) { glDeleteTextures(1, &m_defaultToonTex); m_defaultToonTex = 0; }
    if (m_program != 0) { glDeleteProgram(m_program); m_program = 0; }
    if (m_edgeProgram != 0) { glDeleteProgram(m_edgeProgram); m_edgeProgram = 0; }
}

} // namespace mmdwall
