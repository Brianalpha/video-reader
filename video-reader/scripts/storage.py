"""TTL-based, per-item media cache. Never store cookies or playback URLs."""

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from media import ffmpeg_path
from settings import LIMIT, TTL

OWNED = re.compile(
    r"(?:[a-f0-9]{64}\.(?:(?:(?:zh|en|original|asr)\.)?json|alias|used|scenes|(?:direct|auto|text)-\d+\.vision|scan-(?:bottom|full)-\d+\.ocr|(?:audio|video|both)(?:\.info)?|(?:layout|text|auto|motion|direct)-\d+\.(?:jpg|ocr))|tmp[\w-]+\.part)"
)


def fresh(path):
    try:
        st = path.stat()
        return st.st_size > 0 and time.time() - st.st_mtime < TTL
    except OSError:
        return False


def load(path):
    if fresh(path):
        try:
            return json.loads(path.read_text("utf8"))
        except (ValueError, OSError):
            return None


def atomic(path, content):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, suffix=".part", delete=False
        ) as f:
            tmp = Path(f.name)
            f.write(content)
        tmp.replace(path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def save(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False).encode("utf8"))


# Per-item access markers keep recency independent of the fixed creation TTL.
# A one-byte Windows file lock protects active downloads from concurrent sweeps.
@contextmanager
def lease(base, wait=True):
    import msvcrt

    marker = base.with_suffix(".used")
    deadline = time.monotonic() + (300 if wait else 0)
    while True:
        handle = None
        try:
            handle = marker.open("a+b")
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError:
            if handle:
                handle.close()
            if not wait:
                yield False
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("缓存正在被其他读取任务使用，请稍后再试") from None
            time.sleep(0.2)
    try:
        if wait:
            os.utime(marker, None)
        yield True
    finally:
        handle.close()


def entries(folder):
    for f in folder.iterdir():
        if not OWNED.fullmatch(f.name) or f.is_symlink() or not f.is_file():
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        yield f, st


def cleanup(folder, purge, limit=LIMIT):
    now = time.time()
    groups = {}
    for f, st in entries(folder):
        if f.suffix == ".part":
            if now - st.st_mtime >= TTL:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    continue
            continue
        groups.setdefault(f.name[:64], []).append((f, st))

    def recent(items):
        return next(
            (st.st_mtime for f, st in items if f.suffix == ".used"),
            max(st.st_mtime for f, st in items),
        )

    # Trim oversized items before applying LRU so a single large download
    # cannot flush unrelated transcripts which would still fit.
    sizes = {
        gid: sum(st.st_size for _, st in items if now - st.st_mtime < TTL)
        for gid, items in groups.items()
    }
    ordered = sorted(
        groups.items(), key=lambda pair: (sizes[pair[0]] <= limit, recent(pair[1]))
    )
    planned = sum(sizes.values())
    for gid, items in ordered:
        if (
            not purge
            and planned <= limit
            and not any(now - st.st_mtime >= TTL for _, st in items)
            and any(f.suffix != ".used" for f, _ in items)
        ):
            continue
        marker = folder / (gid + ".used")
        left = False
        with lease(marker, False) as acquired:
            if not acquired:
                continue
            evict = planned > limit
            # Oversized single items should not take the newly produced transcript
            # or vision evidence with them when the media can be discarded instead.
            new_size = sizes[gid]
            trim = evict and new_size > limit
            if trim:
                items = sorted(items, key=lambda x: x[1].st_size, reverse=True)
            removed_media = set()
            # Expired files always go first. Skip changed files from newer runs.
            for f, st in items:
                if f.suffix == ".used":
                    continue
                try:
                    drop = (
                        (evict and not trim)
                        or (trim and new_size > limit)
                        or f.with_suffix("") in removed_media
                        or (
                            f.suffix == ".ocr"
                            and f.with_suffix(".jpg") in removed_media
                        )
                    )
                    if (
                        purge or drop or now - st.st_mtime >= TTL
                    ) and st.st_mtime_ns == f.stat().st_mtime_ns:
                        f.unlink(missing_ok=True)
                        removed_media.add(f)
                        if now - st.st_mtime < TTL:
                            planned -= st.st_size
                            new_size -= st.st_size
                    else:
                        left = True
                except OSError:
                    left = True
        if not left:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                continue


def stats(folder):
    sizes = {}
    for f, st in entries(folder):
        k = f.suffix[1:]
        if k != "used":
            sizes[k] = sizes.get(k, 0) + st.st_size
    return {
        "folder": str(folder),
        "bytes": sum(sizes.values()),
        "by_type": sizes,
        "ttl_hours": TTL // 3600,
        "max_mib": LIMIT // 1024**2,
    }


def probe(path):
    p = subprocess.run(
        [
            ffmpeg_path(),
            "-nostdin",
            "-hide_banner",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(path),
        ],
        capture_output=True,
        check=False,
        timeout=15,
    )
    lines = p.stderr.decode("utf8", errors="ignore").splitlines()
    streams = [line for line in lines if line.lstrip().startswith("Stream #")]
    audio = any("Audio:" in line for line in streams)
    video = any("Video:" in line and "attached pic" not in line for line in streams)
    kind = (
        "both" if audio and video else "video" if video else "audio" if audio else None
    )
    duration = 0
    for line in lines:
        m = re.match(r"^\s*Duration: (\d+):(\d+):([\d.]+)", line)
        if m:
            duration = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
            break
    return kind, duration


def tracks(path, info):
    kind, seconds = probe(path)
    expected = info.get("seconds") or 0
    if seconds and expected and seconds + max(1, 0.03 * expected) < expected:
        raise RuntimeError("媒体短于标称时长，可能只获取了预览片段，未写入缓存")
    if seconds > expected or not expected:
        info["seconds"] = seconds
    return kind


def store_media(base, path, info):
    # Only move private staging files. Refresh their time even when the source
    # server supplied a Last-Modified date in the past.
    kind = tracks(path, info)
    if not kind:
        raise RuntimeError("下载结果没有可解码的音轨或画面")
    target = base.with_suffix("." + kind)
    os.utime(path, None)
    path.replace(target)
    save(base.with_suffix("." + kind + ".info"), info)
    return target, kind


def publish(staged, base):
    """Swap this item's files under its lease. Roll back a failed replacement."""

    def artifacts(key):
        return [
            p
            for p in key.parent.glob(key.stem + ".*")
            if OWNED.fullmatch(p.name)
            and p.suffix not in (".alias", ".used")
            and p.is_file()
            and not p.is_symlink()
        ]

    new = artifacts(staged)
    if not new:
        raise RuntimeError("没有可提交的刷新结果")
    previous = staged.parent / "previous"
    previous.mkdir()
    moved = []
    try:
        for src in artifacts(base):
            dst = previous / src.name
            src.replace(dst)
            moved.append((src, dst))
        for src in new:
            dst = base.parent / src.name
            src.replace(dst)
            moved.append((src, dst))
    except OSError:
        for src, dst in reversed(moved):
            dst.replace(src)
        raise


def pick(base, visual):
    for kind in ("video", "both") if visual else ("audio", "both"):
        path = base.with_suffix("." + kind)
        info = load(base.with_suffix("." + kind + ".info"))
        if info and fresh(path):
            return path, info, kind
    return None
