/* monoaot: Mono's ahead-of-time compiler, run from a Unity game's own runtime (mono-2.0-bdwgc.dll carries the AOT
 * compiler). Native Windows tool, built by unitykit/aot/build_tool.py:
 *   monoaot <mono-2.0-bdwgc.dll> <Managed dir> <etc dir> <mono options...> <assembly.dll>
 * e.g.  monoaot mono.dll Managed etc --aot=asmonly,outfile=X.s Managed/Assembly-CSharp.dll
 * Using the game's very runtime keeps the image's version, options and GUIDs exactly what it accepts at load. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>

typedef int (*t_main)(int, char**);
typedef void (*t_dirs)(const char*, const char*);
typedef void (*t_path)(const char*);

static HMODULE mono_mod;
/* a crash inside the AOT compiler: where, as an offset into the Mono DLL (diagnosis) */
static LONG WINAPI on_crash(EXCEPTION_POINTERS* e)
{
    ULONG_PTR at = (ULONG_PTR)e->ExceptionRecord->ExceptionAddress;
    fprintf(stderr, "monoaot: exception %08lx at %p (mono+%llx), reading %p\n", e->ExceptionRecord->ExceptionCode, (void*)at,
            (unsigned long long)(at - (ULONG_PTR)mono_mod), e->ExceptionRecord->NumberParameters > 1 ? (void*)e->ExceptionRecord->ExceptionInformation[1] : 0);
    CONTEXT* c = e->ContextRecord;
    ULONG_PTR* sp = (ULONG_PTR*)c->Rsp;
    fprintf(stderr, "monoaot: stack");
    for (int i = 0; i < 64; i++) if (sp[i] - (ULONG_PTR)mono_mod < 0x2000000) fprintf(stderr, " mono+%llx", (unsigned long long)(sp[i] - (ULONG_PTR)mono_mod));
    fprintf(stderr, "\n");
    fflush(stderr);
    return EXCEPTION_CONTINUE_SEARCH;
}

int main(int argc, char** argv)
{
    if (argc < 6) { fprintf(stderr, "usage: monoaot <mono dll> <Managed dir> <etc dir> <options...> <assembly>\n"); return 2; }
    HMODULE m = LoadLibraryA(argv[1]);
    mono_mod = m;
    AddVectoredExceptionHandler(0, on_crash);
    if (!m) { fprintf(stderr, "LoadLibrary(%s) failed: %lu\n", argv[1], GetLastError()); return 1; }
    t_main mono_main = (t_main)GetProcAddress(m, "mono_main");
    t_dirs mono_set_dirs = (t_dirs)GetProcAddress(m, "mono_set_dirs");
    t_path mono_set_assemblies_path = (t_path)GetProcAddress(m, "mono_set_assemblies_path");
    if (!mono_main || !mono_set_dirs || !mono_set_assemblies_path) { fprintf(stderr, "not a Mono runtime\n"); return 1; }
    mono_set_dirs(argv[2], argv[3]);
    mono_set_assemblies_path(argv[2]);
    /* mono_main(argc, argv): argv[0] is the program name, then the options and the assembly */
    int n = argc - 3;
    char** a = calloc((size_t)n + 1, sizeof *a);
    a[0] = "mono";
    for (int i = 4; i < argc; i++) a[i - 3] = argv[i];
    return mono_main(n, a);
}
