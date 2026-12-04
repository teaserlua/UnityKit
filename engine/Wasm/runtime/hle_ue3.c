/* Small Win32 / D3DX pieces Unreal Engine 3 games (Rocket League and the like) import that nothing else covered:
   the CRT's error box asks for GetLastActivePopup, UE3's D3D9 driver links d3dx9/d3dcompiler for shader tools it only
   uses when a shader cache is missing, and its Windows input code queries IME and keyboard state. */
#include "host.h"

#include <string.h>

#define E_FAIL 0x80004005u
#define E_NOTIMPL 0x80004001u

/* user32 */
HLE(GetLastActivePopup) { RET(A1); }
STUB(ShowOwnedPopups, 1)
STUB(GetInputState, 0)
/* nTypeFlag 0: keyboard type (4 = enhanced 101/102-key), 1: subtype, 2: function keys (12) */
HLE(GetKeyboardType) { RET(A1 == 0 ? 4 : A1 == 2 ? 12 : 0); }
static uint16_t up16(uint16_t ch) { return (ch >= 'a' && ch <= 'z') || (ch >= 0xE0 && ch <= 0xFE && ch != 0xF7) ? ch - 32 : ch; }
HLE(CharUpperW)
{
    if (A1 < 0x10000) { RET(up16((uint16_t)A1)); return; }
    for (uint64_t p = A1; LD16(p); p += 2) ST16(p, up16((uint16_t)LD16(p)));
    RET(A1);
}

/* imm32: no IME in the browser */
STUB(ImmGetDefaultIMEWnd, 0)
STUB(ImmGetOpenStatus, 0)
STUB(ImmSetOpenStatus, 1)
STUB(ImmIsUIMessageW, 0)
STUB(ImmGetVirtualKey, 0)

/* kernel32 */
HLE(lstrcmpiW)
{
    uint64_t a = A1, b = A2;
    for (;; a += 2, b += 2) {
        uint16_t x = up16((uint16_t)LD16(a)), y = up16((uint16_t)LD16(b));
        if (x != y) { RET(x < y ? (uint64_t)(int64_t)-1 : 1); return; }
        if (!x) break;
    }
    RET(0);
}
/* LocalReAlloc(h, bytes, flags): LMEM_MODIFY (0x80) only changes flags */
HLE(LocalReAlloc) { RET((A3 & 0x80) ? A1 : g_realloc(A1, A2)); }

/* advapi32 / psapi / ole32 */
STUB(RegisterEventSourceA, 0)
STUB(ReportEventA, 1)
STUB(GetPerformanceInfo, 0)
HLE(CreateStreamOnHGlobal) { if (A3) STP(A3, 0); RET(E_NOTIMPL); }

/* d3dx9_43 */
STUB(D3DXCheckVersion, 1)
STUB(D3DXDebugMute, 0)
/* D3DXCompileShader(src, len, defines, include, entry, profile, flags, ppShader, ppErrors, ppConstants) */
HLE(D3DXCompileShader)
{
    for (int i = 8; i <= 10; i++) if (ARG(i)) STP(ARG(i), 0);
    RET(E_FAIL);
}
/* D3DXPreprocessShader(src, len, defines, include, ppText, ppErrors) */
HLE(D3DXPreprocessShader) { if (ARG(5)) STP(ARG(5), 0); if (ARG(6)) STP(ARG(6), 0); RET(E_FAIL); }
HLE(D3DXDisassembleShader) { if (A4) STP(A4, 0); RET(E_FAIL); }
/* D3DXMatrixInverse(out, pDeterminant, m): row-major 4x4 floats; returns out, or NULL when singular */
static float ldf(uint64_t a) { uint32_t u = (uint32_t)LD32(a); float f; memcpy(&f, &u, 4); return f; }
static void stf(uint64_t a, float f) { uint32_t u; memcpy(&u, &f, 4); ST32(a, u); }
HLE(D3DXMatrixInverse)
{
    float m[16], inv[16];
    for (int i = 0; i < 16; i++) m[i] = ldf(A3 + 4ull * i);
    inv[0] = m[5] * m[10] * m[15] - m[5] * m[11] * m[14] - m[9] * m[6] * m[15] + m[9] * m[7] * m[14] + m[13] * m[6] * m[11] - m[13] * m[7] * m[10];
    inv[4] = -m[4] * m[10] * m[15] + m[4] * m[11] * m[14] + m[8] * m[6] * m[15] - m[8] * m[7] * m[14] - m[12] * m[6] * m[11] + m[12] * m[7] * m[10];
    inv[8] = m[4] * m[9] * m[15] - m[4] * m[11] * m[13] - m[8] * m[5] * m[15] + m[8] * m[7] * m[13] + m[12] * m[5] * m[11] - m[12] * m[7] * m[9];
    inv[12] = -m[4] * m[9] * m[14] + m[4] * m[10] * m[13] + m[8] * m[5] * m[14] - m[8] * m[6] * m[13] - m[12] * m[5] * m[10] + m[12] * m[6] * m[9];
    inv[1] = -m[1] * m[10] * m[15] + m[1] * m[11] * m[14] + m[9] * m[2] * m[15] - m[9] * m[3] * m[14] - m[13] * m[2] * m[11] + m[13] * m[3] * m[10];
    inv[5] = m[0] * m[10] * m[15] - m[0] * m[11] * m[14] - m[8] * m[2] * m[15] + m[8] * m[3] * m[14] + m[12] * m[2] * m[11] - m[12] * m[3] * m[10];
    inv[9] = -m[0] * m[9] * m[15] + m[0] * m[11] * m[13] + m[8] * m[1] * m[15] - m[8] * m[3] * m[13] - m[12] * m[1] * m[11] + m[12] * m[3] * m[9];
    inv[13] = m[0] * m[9] * m[14] - m[0] * m[10] * m[13] - m[8] * m[1] * m[14] + m[8] * m[2] * m[13] + m[12] * m[1] * m[10] - m[12] * m[2] * m[9];
    inv[2] = m[1] * m[6] * m[15] - m[1] * m[7] * m[14] - m[5] * m[2] * m[15] + m[5] * m[3] * m[14] + m[13] * m[2] * m[7] - m[13] * m[3] * m[6];
    inv[6] = -m[0] * m[6] * m[15] + m[0] * m[7] * m[14] + m[4] * m[2] * m[15] - m[4] * m[3] * m[14] - m[12] * m[2] * m[7] + m[12] * m[3] * m[6];
    inv[10] = m[0] * m[5] * m[15] - m[0] * m[7] * m[13] - m[4] * m[1] * m[15] + m[4] * m[3] * m[13] + m[12] * m[1] * m[7] - m[12] * m[3] * m[5];
    inv[14] = -m[0] * m[5] * m[14] + m[0] * m[6] * m[13] + m[4] * m[1] * m[14] - m[4] * m[2] * m[13] - m[12] * m[1] * m[6] + m[12] * m[2] * m[5];
    inv[3] = -m[1] * m[6] * m[11] + m[1] * m[7] * m[10] + m[5] * m[2] * m[11] - m[5] * m[3] * m[10] - m[9] * m[2] * m[7] + m[9] * m[3] * m[6];
    inv[7] = m[0] * m[6] * m[11] - m[0] * m[7] * m[10] - m[4] * m[2] * m[11] + m[4] * m[3] * m[10] + m[8] * m[2] * m[7] - m[8] * m[3] * m[6];
    inv[11] = -m[0] * m[5] * m[11] + m[0] * m[7] * m[9] + m[4] * m[1] * m[11] - m[4] * m[3] * m[9] - m[8] * m[1] * m[7] + m[8] * m[3] * m[5];
    inv[15] = m[0] * m[5] * m[10] - m[0] * m[6] * m[9] - m[4] * m[1] * m[10] + m[4] * m[2] * m[9] + m[8] * m[1] * m[6] - m[8] * m[2] * m[5];
    float det = m[0] * inv[0] + m[1] * inv[4] + m[2] * inv[8] + m[3] * inv[12];
    if (A2) stf(A2, det);
    if (det == 0.0f) { RET(0); return; }
    for (int i = 0; i < 16; i++) stf(A1 + 4ull * i, inv[i] / det);
    RET(A1);
}

/* d3dcompiler_43: only reached by the D3D11 path when a shader isn't in the cooked cache */
HLE(D3DCompile) { if (ARG(10)) STP(ARG(10), 0); if (ARG(11)) STP(ARG(11), 0); RET(E_FAIL); }
HLE(D3DPreprocess) { if (ARG(6)) STP(ARG(6), 0); if (ARG(7)) STP(ARG(7), 0); RET(E_FAIL); }
HLE(D3DReflect) { if (A4) STP(A4, 0); RET(E_FAIL); }
