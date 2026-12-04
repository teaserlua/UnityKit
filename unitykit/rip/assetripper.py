"""AssetRipper location (UnityKit's own finder in unitykit/ripper.py) and export folder naming.

AssetRipper is used where it is installed (default: tools/AssetRipper, built into UnityKit;
else Downloads/AssetRipper_win_x64). Without one, the free AssetRipper (GPL-3.0) is downloaded once into %LOCALAPPDATA%/UnityKit.
"""
from pathlib import Path

from .context import StepError


def ensure(ctx, allow_download=True):
    from .. import ripper
    exe = ripper.find_assetripper(ctx.settings.get("assetripper_exe") or None)
    if exe:
        return exe
    if allow_download and not ctx.dry_run:
        try:
            return ripper.download_assetripper(ctx.log)
        except SystemExit as e:
            raise StepError(str(e))
    raise StepError("No AssetRipper found - put AssetRipper_win_x64 in Downloads or set it in Settings")


def game_name(game_dir):
    """The game's name: <Name>_Data minus _Data, else the folder name."""
    game_dir = Path(game_dir)
    for c in sorted(game_dir.iterdir()):
        if c.is_dir() and c.name.endswith("_Data") and c.name != "MonoBleedingEdge_Data":
            return c.name[:-5]
    return game_dir.name


def export_folder(game_dir):
    """A new folder next to the game named after it: '<Game> Export', '<Game> Export (2)', ..."""
    game_dir = Path(game_dir)
    safe = "".join(ch for ch in game_name(game_dir) if ch not in '<>:"/\\|?*').strip() or "Game"
    base = game_dir.parent / f"{safe} Export"
    out, n = base, 2
    while out.exists() and any(out.iterdir()):
        out = base.with_name(f"{base.name} ({n})")
        n += 1
    return out
