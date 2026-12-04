"""UnityKit.exe's entry point (also runnable as a script).

No arguments: the window. With arguments: the command line, which is how the window builds and serves games (in a
child process, so a build can be stopped and the window never freezes). --run-py runs a helper script with the
packaged Python, for PCs without one."""
import multiprocessing
import os
import sys
from pathlib import Path


def console():
    """a windowed exe has no stdout of its own; the window's pipe is fd 1"""
    if sys.stdout is None:
        sys.stdout = open(1, "w", encoding="utf-8", errors="replace", closefd=False)
    if sys.stderr is None:
        sys.stderr = sys.stdout
    for s in (sys.stdout, sys.stderr):   # Unity logs non-Latin text; never crash on it
        if hasattr(s, "reconfigure"):
            s.reconfigure(errors="replace")


def leave(code):
    if code is not None and not isinstance(code, int):
        print(f"error: {code}", flush=True)      # SystemExit("message"): the reason the command stopped
    sys.stdout.flush()
    os._exit(code if isinstance(code, int) else (0 if code is None else 1))


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    if len(sys.argv) > 2 and sys.argv[1] == "--run-py":
        import runpy
        console()
        sys.argv = sys.argv[2:]
        sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[0])))
        try:
            runpy.run_path(sys.argv[0], run_name="__main__")
        except SystemExit as e:
            leave(e.code)
        leave(0)
    if len(sys.argv) > 1:
        console()
        from unitykit.cli import main
        try:
            code = main(sys.argv[1:])
        except SystemExit as e:
            code = e.code
        leave(code)
    from unitykit.gui import main
    main()
