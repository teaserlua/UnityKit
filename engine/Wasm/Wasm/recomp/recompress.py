"""Shrink an already published web build: game files stored raw (built without --compress) are deflated block by block,
the format the runtime reads with compress=True (uew_files.js). Works from the published folder alone, so a build can
be made smaller after the original game is gone.

    python -m Wasm.recomp.recompress <web folder> [--level 9]

Files that don't shrink (audio, already compressed data) stay as they are, block by block."""
import argparse
import os
import shutil
import sys
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

BLOCK = 1 << 20


def _parts(data, i):
    names, k = [], 0
    while True:
        n = f"{i}.{k}" if k else f"{i}"
        if not (data / n).exists():
            return names
        names.append(n)
        k += 1


def _blocks(data, names):
    """the file's bytes again, 1 MiB at a time, read across its parts"""
    buf = b""
    for n in names:
        with open(data / n, "rb") as f:
            while True:
                b = f.read(8 << 20)
                if not b:
                    break
                buf += b
                while len(buf) >= BLOCK:
                    yield buf[:BLOCK]
                    buf = buf[BLOCK:]
    if buf:
        yield buf


def _deflate_one(job):
    data, out, i, names, part, level = job
    sizes, made, f, used = [], [], None, 0
    raw_total = packed = 0

    def start():
        nonlocal f, used
        if f:
            f.close()
        n = f"{i}.{len(made)}" if made else f"{i}"
        made.append(n)
        f, used = open(out / n, "wb"), 0
    start()
    for raw in _blocks(data, names):
        z = zlib.compressobj(level, zlib.DEFLATED, -15)
        c = z.compress(raw) + z.flush()
        blk = c if len(c) < len(raw) * 0.95 else raw
        if used and used + len(blk) > part:
            start()
        f.write(blk)
        used += len(blk)
        sizes.append(len(blk))
        raw_total += len(raw)
        packed += len(blk)
    f.close()
    return i, ",".join(f"{s:x}" for s in sizes), raw_total, packed


def recompress(web, level=9, workers=None, log=print):
    web = Path(web)
    data = web / "data"
    lines = (data / "index.txt").read_text(encoding="utf-8").split("\n")
    head = lines[0].split(" ")
    if head[0] != "uewasm-files":
        raise SystemExit("not a UnityKit data folder")
    part = int(head[2])
    rows = [l.split("\t") for l in lines[1:] if l]
    out = web / "data.new"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    jobs = []
    for i, r in enumerate(rows):
        flag = r[2]
        names = _parts(data, i)
        if flag == "0" and int(r[0]) > 0:
            jobs.append((data, out, i, names, part, level))
        else:
            for n in names:                      # stubs have none; deflated and empty files are kept as they are
                os.link(data / n, out / n)
    before = after = 0
    with ProcessPoolExecutor(workers or max(1, (os.cpu_count() or 2) - 1)) as ex:
        for n, (i, blocks, raw, packed) in enumerate(ex.map(_deflate_one, jobs, chunksize=1)):
            rows[i][2] = "2"
            rows[i] = rows[i][:4] + [blocks]
            before += raw
            after += packed
            if n % 20 == 0:
                log(f"  {n + 1}/{len(jobs)} files, {before / 1048576:.0f} MB -> {after / 1048576:.0f} MB")
    text = f"uewasm-files 2 {part}\n" + "\n".join("\t".join(r) for r in rows) + "\n"
    (out / "index.txt").write_text(text, encoding="utf-8", newline="\n")
    old = web / "data.old"
    if old.exists():
        shutil.rmtree(old)
    data.rename(old)
    out.rename(data)
    shutil.rmtree(old)
    log(f"compressed {len(jobs)} files: {before / 1048576:.0f} MB -> {after / 1048576:.0f} MB "
        f"({100 - 100 * after / max(before, 1):.0f}% smaller)")
    return before, after


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("web")
    ap.add_argument("--level", type=int, default=9)
    a = ap.parse_args(argv)
    recompress(a.web, a.level)


if __name__ == "__main__":
    sys.exit(main())
