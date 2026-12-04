"""Undo: put back what a RipKit step changed.

Every edit is backed up to <base>/_unitykit/backup_<topic>/<path> (the first backup is the original), and every
removed file is moved to <base>/UpgradeQuarantine/<topic>/<path>. Undo copies the backups back and moves the
quarantined files home. Nothing is lost on the way: the current version of every file it overwrites is saved
to <base>/_unitykit/undo_<time>/<topic>/<path> first, so an undo can itself be undone.
"""
import shutil
import time
from pathlib import Path

from .context import StepError

# files a step adds (not edits) that must go when it is undone, so the old and new copies don't clash
ADDED = {
    "fmod_dll": ["Assets/Plugins/FMOD"],
    "stripped": ["Assets/RipKit/Stripped"],
}
# topics one step writes together: undoing either undoes all of them
GROUPS = [("fmod_dll", "fmodfix")]


def added(ctx, topic):
    """project-relative paths a topic's step added"""
    f = ctx.notes / f"added_{topic}.txt"
    return ADDED.get(topic, []) + (f.read_text(encoding="utf-8").splitlines() if f.exists() else [])


def topics(ctx):
    """{topic: (backed-up file count, quarantined item count)}."""
    out = {}
    if ctx.notes.is_dir():
        for d in ctx.notes.glob("backup_*"):
            if d.is_dir():
                out.setdefault(d.name[7:], [0, 0])[0] = sum(1 for p in d.rglob("*") if p.is_file())
        for f in ctx.notes.glob("added_*.txt"):
            out.setdefault(f.stem[6:], [0, 0])
    q = ctx.base / "UpgradeQuarantine"
    if q.is_dir():
        for d in q.iterdir():
            if d.is_dir():
                out.setdefault(d.name, [0, 0])[1] = sum(1 for _ in d.iterdir())
    return {k: tuple(v) for k, v in sorted(out.items())}


def list_topics(ctx):
    ctx.require_project()
    t = topics(ctx)
    if not t:
        ctx.ok("Nothing to undo: no backups or quarantined files yet")
        return t
    ctx.log("  Undoable topics (backed-up files / quarantined items):")
    for k, (b, q) in t.items():
        ctx.log(f"    {k:<28} {b:>5} / {q}")
    ctx.log("  Type one in 'Topic' and run Undo.")
    return t


def _home(ctx, rel):
    """Where a backed-up/quarantined path came from (paths are stored relative to the project when possible)."""
    for root in [ctx.project, ctx.export_root, ctx.game_dir]:
        if root and (root / rel).parent.exists():
            return root / rel
    return ctx.project / rel


def _save_current(ctx, target, undo_dir, rel):
    if target.exists():
        dest = undo_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if target.is_dir():
            shutil.copytree(target, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(target, dest)


def undo(ctx, topic):
    ctx.require_project()
    topic = (topic or "").strip()
    if not topic:
        list_topics(ctx)
        raise StepError("Pick a topic to undo (listed above)")
    for g in GROUPS:
        if topic in g:
            have = topics(ctx)
            for t in g:
                if t in have:
                    _undo_one(ctx, t, skip_under=[a for x in g for a in added(ctx, x)])
            return
    _undo_one(ctx, topic)


def _undo_one(ctx, topic, skip_under=()):
    t = topics(ctx)
    if topic not in t:
        raise StepError(f"No backups or quarantine for '{topic}' (have: {', '.join(t) or 'none'})")
    undo_dir = ctx.notes / ("undo_" + time.strftime("%Y%m%d_%H%M%S")) / topic
    restored = moved = removed = skipped = 0
    if ctx.dry_run:
        b, q = t[topic]
        ctx.log(f"  [dry run] would restore {b} file(s), move back {q} quarantined item(s)"
                + (f", and set aside {', '.join(added(ctx, topic))}" if added(ctx, topic) else ""))
        return
    # files the step added
    for rel in added(ctx, topic):
        p = ctx.project / rel
        if p.exists():
            ctx.quarantine(p, "undone_" + topic)
            removed += 1
            ctx.log(f"    set aside {rel} (added by the step) -> UpgradeQuarantine/undone_{topic}")
    # backups
    bdir = ctx.notes / ("backup_" + topic)
    if bdir.is_dir():
        for src in sorted(p for p in bdir.rglob("*") if p.is_file()):
            rel = src.relative_to(bdir)
            if any(rel.as_posix().startswith(a + "/") for a in list(skip_under) + added(ctx, topic)):
                continue      # inside a folder the step added - it was set aside as a whole
            target = _home(ctx, rel)
            _save_current(ctx, target, undo_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            restored += 1
    # quarantine: move each quarantined item home; plain folders that only hold items are walked into
    qdir = ctx.base / "UpgradeQuarantine" / topic
    stack = [qdir] if qdir.is_dir() else []
    while stack:
        d = stack.pop()
        for src in sorted(d.iterdir()):
            if src.name.endswith(".meta"):
                continue
            rel = src.relative_to(qdir)
            target = _home(ctx, rel)
            meta = Path(str(src) + ".meta")
            if src.is_dir() and not meta.exists() and target.is_dir():
                stack.append(src)
                continue
            if target.exists():
                ctx.warn(f"{rel} exists again - left in quarantine")
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(target))
            if meta.exists():
                shutil.move(str(meta), str(target) + ".meta")
            moved += 1
    ctx.ok(f"undid '{topic}': {restored} file(s) restored, {moved} item(s) back from quarantine, {removed} added "
           f"folder(s) set aside, {skipped} skipped")
    if restored:
        ctx.log(f"  The versions that were replaced are in {ctx.rel(undo_dir)}")
    ctx.log("  Reopen the project in Unity (don't save scenes it had open) so it picks the old files up.")
