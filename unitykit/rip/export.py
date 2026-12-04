"""AssetRipper export for the project-fix steps, through UnityKit's AssetRipper driver (unitykit.ripper).

AssetRipper runs headless on its local web API. Two script modes:
  dll        keep the game's original C# DLLs as plugins (DllExportWithoutRenaming). Mono games only; the fastest,
             most faithful route to a Unity WebGL rebuild, since nothing is decompiled.
  decompile  decompiled C# scripts (Hybrid). Needed for IL2CPP (its C# is machine code; il2csharp fills the bodies)
             and when you want to edit the game's code.
The default is dll for Mono and decompile for IL2CPP. The export goes to builds/<game>_webgl/project, where the
Unity WebGL rebuild also looks, unless a Project path was given.
"""
from pathlib import Path

from .context import StepError


def default_mode(ctx):
    backend = (ctx.recon.backend if ctx.recon else "") or ""
    return "decompile" if "IL2CPP" in backend.upper() else "dll"


def export(ctx, out_dir=None, scripts=None):
    if not ctx.game_dir:
        raise StepError("Pick the game folder on the Game page first")
    from .. import ripper
    from ..paths import webgl_dir
    from .assetripper import game_name
    mode = scripts or default_mode(ctx)
    out = Path(out_dir) if out_dir else (ctx.export_dest or webgl_dir(game_name(ctx.game_dir)) / "project")
    exe = ripper.find_assetripper(ctx.settings.get("assetripper_exe") or None)
    ctx.log(f"  AssetRipper: {exe or 'not found (the free one is downloaded on first use)'}")
    ctx.log(f"  Scripts: {mode}  ->  {out}")
    if ctx.dry_run:
        return out
    if out.exists() and any(out.iterdir()):
        proj = out / "ExportedProject"
        if (proj / "Assets").is_dir():
            ctx.ok(f"already exported: using {proj}")
        else:
            raise StepError(f"{out} is not empty and holds no export; pick an empty Project folder")
    else:
        settings = {"ScriptExportMode": "DllExportWithoutRenaming"} if mode == "dll" else {}
        try:
            proj = ripper.rip(ctx.game_dir, out, exe, fix=False, settings=settings, bodies=False, log=ctx.log)
        except SystemExit as e:
            raise StepError(str(e))
        except RuntimeError as e:
            raise StepError(f"AssetRipper: {e}")
    game, recon = ctx.game_dir, ctx.recon
    ctx.set_target(proj)
    ctx.game_dir, ctx.recon = game, recon
    ctx.ok(f"project: {proj}")
    return out
