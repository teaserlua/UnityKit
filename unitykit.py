"""UnityKit entry point: python unitykit.py <command> ... (see python unitykit.py --help)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
for _s in (sys.stdout, sys.stderr):   # Unity logs non-Latin text (asset names); a cp1252 console must not crash on it
    if _s is not None and hasattr(_s, "reconfigure"):
        _s.reconfigure(errors="replace")
from unitykit.cli import main

if __name__ == "__main__":
    sys.exit(main())
