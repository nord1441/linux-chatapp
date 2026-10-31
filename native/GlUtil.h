//
// Small shared GLES 3.0 helpers (shader compile/link + error logging).
// Header-only, inline. GL entry points come from libepoxy (the same dispatch
// GTK uses), so they work inside the GtkGLArea context on any driver.
//
#ifndef MMDWALL_GL_UTIL_H_
#define MMDWALL_GL_UTIL_H_

#include <cstdio>

#include <epoxy/gl.h>

namespace mmdwall {

#define MMDWALL_LOGI(...) do { std::fprintf(stderr, "[mmd] I: " __VA_ARGS__); std::fputc('\n', stderr); } while (0)
#define MMDWALL_LOGW(...) do { std::fprintf(stderr, "[mmd] W: " __VA_ARGS__); std::fputc('\n', stderr); } while (0)
#define MMDWALL_LOGE(...) do { std::fprintf(stderr, "[mmd] E: " __VA_ARGS__); std::fputc('\n', stderr); } while (0)

// Compile a single shader stage. Returns 0 on failure (logs the info log).
inline GLuint CompileShader(GLenum type, const char* src) {
    GLuint shader = glCreateShader(type);
    if (shader == 0) {
        MMDWALL_LOGE("glCreateShader failed (type=%d)", static_cast<int>(type));
        return 0;
    }
    glShaderSource(shader, 1, &src, nullptr);
    glCompileShader(shader);
    GLint status = GL_FALSE;
    glGetShaderiv(shader, GL_COMPILE_STATUS, &status);
    if (status != GL_TRUE) {
        char log[2048];
        GLsizei len = 0;
        glGetShaderInfoLog(shader, sizeof(log), &len, log);
        MMDWALL_LOGE("Shader compile error (type=%d): %.*s",
                     static_cast<int>(type), static_cast<int>(len), log);
        glDeleteShader(shader);
        return 0;
    }
    return shader;
}

// Compile + link a program from vertex/fragment source. Returns 0 on failure.
inline GLuint BuildProgram(const char* vertSrc, const char* fragSrc) {
    GLuint vert = CompileShader(GL_VERTEX_SHADER, vertSrc);
    if (vert == 0) return 0;
    GLuint frag = CompileShader(GL_FRAGMENT_SHADER, fragSrc);
    if (frag == 0) {
        glDeleteShader(vert);
        return 0;
    }
    GLuint prog = glCreateProgram();
    if (prog == 0) {
        MMDWALL_LOGE("glCreateProgram failed");
        glDeleteShader(vert);
        glDeleteShader(frag);
        return 0;
    }
    glAttachShader(prog, vert);
    glAttachShader(prog, frag);
    glLinkProgram(prog);
    glDetachShader(prog, vert);
    glDetachShader(prog, frag);
    glDeleteShader(vert);
    glDeleteShader(frag);
    GLint status = GL_FALSE;
    glGetProgramiv(prog, GL_LINK_STATUS, &status);
    if (status != GL_TRUE) {
        char log[2048];
        GLsizei len = 0;
        glGetProgramInfoLog(prog, sizeof(log), &len, log);
        MMDWALL_LOGE("Program link error: %.*s", static_cast<int>(len), log);
        glDeleteProgram(prog);
        return 0;
    }
    return prog;
}

} // namespace mmdwall

#endif // MMDWALL_GL_UTIL_H_
