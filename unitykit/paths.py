"""Where UnityKit keeps things.

ROOT    the UnityKit folder (inside UnityKit.exe: its unpacked temporary folder, which holds engine/ and tools/)
HOME    where output goes: the UnityKit folder, or the folder that holds UnityKit.exe
BUILDS  HOME/builds: <game>/ (static recompile), <game>_webgl/{project,web} (Unity WebGL), <game>_apk/ (unpacked APKs)
"""
import re
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
HOME = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[1]
BUILDS = HOME / "builds"
TOOLS = ROOT / "tools"


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "").strip("_") or "game"


def webgl_dir(name: str) -> Path:
    """builds/<game>_webgl: project/ (the AssetRipper export) and web/ (the Unity WebGL build)"""
    return BUILDS / (safe_name(name) + "_webgl")


def cli_prefix() -> list:
    """the command line: UnityKit.exe runs it itself, else python unitykit.py"""
    return [sys.executable] if FROZEN else [sys.executable, str(HOME / "unitykit.py")]
