"""Full transcript first, with targeted visual review and 24h local caching."""

import argparse
import hashlib
import math
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from media import embedded, extract_audio
from settings import HOME
from source import canonical, decode, douyin, generic, get_bytes, resolve, usable_subs
from speech import transcribe
from storage import (
    TTL,
    cleanup,
    invalidate,
    lease,
    load,
    pick,
    probe,
    save,
    stats,
    store_media,
    tracks,
)
from visual import cues, locate, review, scan

CACHE = HOME / "cache"
JOBS = HOME / "jobs"


def stamp(t):
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def key(url):
    if "://" not in url:
        st = Path(url).stat()
        url_stamp = 0
        for ext in (".srt", ".vtt", ".ass"):
            side = Path(url).with_suffix(ext)
            if side.exists():
                url_stamp += side.stat().st_mtime_ns
        url += str(url_stamp)
        url += f" {st.st_size} {st.st_mtime_ns}"
    return CACHE / (hashlib.sha256(("v2 " + url).encode()).hexdigest() + ".json")


def sweep(purge):
    for folder in (CACHE, JOBS):
        folder.mkdir(exist_ok=True, parents=True)
    cleanup(CACHE, purge)
    for f in JOBS.glob("job-*"):
        try:
            if (
                f.is_dir()
                and not f.is_symlink()
                and not f.is_junction()
                and time.time() - f.stat().st_mtime > TTL
            ):
                # Windows refuses removal while a running job holds this file.
                (f / ".active").unlink(missing_ok=True)
                shutil.rmtree(f, ignore_errors=True)
        except OSError:
            continue


@contextmanager
def job():
    with tempfile.TemporaryDirectory(dir=JOBS, prefix="job-") as stage:
        folder = Path(stage)
        with (folder / ".active").open("xb"):
            yield folder


def remember(f, doc):
    save(f, doc)


def load_transcript(f):
    doc = load(f)
    if not isinstance(doc, dict):
        return None
    if doc.get("method") == "独立字幕" and not usable_subs(
        doc["rows"], doc["info"]["seconds"]
    ):
        return None
    return doc


def cached(f, args):
    if (
        args.no_cache
        or args.refresh
        or args.ocr
        or args.frames
        or args.at
        or args.review
    ):
        return None
    doc = load_transcript(f)
    if not doc or (
        doc.get("sampled")
        and (not args.quick or args.window or args.export or args.find)
    ):
        return None
    return doc


def distributed(rows, n):
    if len(rows) <= n:
        return rows
    if n == 1:
        return rows[:1]
    return [rows[round(i * (len(rows) - 1) / (n - 1))] for i in range(n)]


def present(doc, args, hit, start, files=()):
    info = doc["info"]
    rows = doc["rows"]
    if args.window:
        a, b = args.window
        rows = [r for r in rows if r[1] > a and r[0] < b]
    if args.find:
        matches = {
            j
            for i, (_, _, s) in enumerate(rows)
            if args.find.casefold() in s.casefold()
            for j in (i - 1, i, i + 1)
        }
        rows = [r for i, r in enumerate(rows) if i in matches]
    if args.export:
        with args.export.open("x", encoding="utf8") as w:
            for a, b, s in doc["rows"]:
                w.write(f"[{stamp(a)}] {s}\n")
    print(
        f"{info.get('author', '')} {info.get('title', '')} | {stamp(round(info['seconds']))} | {doc['method']} | {'文本缓存' if hit else '媒体缓存' if doc.get('reused') else str(doc.get('bytes', 0)) + ' B'} | {time.monotonic() - start:.2f}s"
    )
    if doc.get("sampled"):
        print("长视频快速预览，抽取全程分布的 12 段，未覆盖全部内容")
    if doc.get("warning"):
        print(doc["warning"])
    if info["chapters"]:
        print(
            "章节",
            " ".join(
                stamp(t) + " " + str(name)[:60]
                for t, name in distributed(info["chapters"], 16)
            ),
        )
    lines = [f"[{stamp(a)}] {s}" for a, b, s in rows]
    if args.part:
        page, size = args.part
        print(f"片段 {page}/{math.ceil(len(lines) / size)}")
        lines = lines[(page - 1) * size : page * size]
    if args.limit and sum(len(i) + 1 for i in lines) > args.limit:
        # Distribute samples across time instead of truncating the end of a long talk.
        n = max(
            1,
            min(len(lines), int(args.limit / (sum(map(len, lines)) / len(lines) + 2))),
        )
        lines = distributed(lines, n)
        width = max(1, args.limit // len(lines) - 1)
        lines = [i[:width] for i in lines]
        print("节选（按时间分布，可用 --window 起秒 止秒 或 --limit 扩展）")
    if args.stream and not hit and doc["method"] == "本地语音转写":
        print(f"转写结束，共 {len(rows)} 段")
    elif lines:
        print("\n".join(lines))
    elif not files:
        print("没有匹配片段" if args.find else "此范围未获得可用文字")
    if doc["method"] in ("独立字幕", "本地语音转写"):
        hints = cues(rows, doc.get("timing"))
        if hints:
            print(
                "候选核对时间（估算秒数）",
                " ".join(f"{t:g}s/{mode}" for t, mode in hints[:12]),
            )
    for f in files:
        print(f)


def acquire(url, tmp, args, visual):
    base = key(url)

    def refreshed(*keep):
        if args.refresh and not args.no_cache:
            invalidate(base, keep)
            # A subsequent visual pass in this invocation can use the new tracks.
            args.refresh = False

    if "://" not in url:
        path = Path(url)
        kind, seconds = probe(path)
        info = {"title": path.stem, "author": "", "seconds": seconds, "chapters": []}
        refreshed()
        if not visual:
            for ext in (".srt", ".vtt", ".ass"):
                side = path.with_suffix(ext)
                if not side.exists():
                    continue
                try:
                    rows = decode(side.read_text("utf-8-sig"), ext[1:])
                except (ValueError, OSError, IndexError, KeyError):
                    continue
                if usable_subs(rows, seconds):
                    return info, rows, path, None, 0
        return info, [], path, kind or "both", 0
    if not args.refresh and not args.no_cache:
        hit = pick(base, visual)
        if hit:
            path, info, kind = hit
            return info, [], path, kind, 0
    if url.startswith("https://www.douyin.com/video/"):
        from playwright.sync_api import Error as BrowserError

        try:
            info, rows, headers, audio, video = douyin(url, visual)
            if rows:
                refreshed()
                return info, rows, None, None, 0
            path = get_bytes(
                video if visual else audio + video, headers, tmp / "source.mp4"
            )
        except (
            BrowserError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OSError,
        ) as exc:
            from yt_dlp.utils import DownloadError

            try:
                info, rows, path = generic(url, tmp, visual)
            except (
                DownloadError,
                RuntimeError,
                ValueError,
                OSError,
                KeyError,
                TypeError,
            ):
                raise RuntimeError(
                    "未能读取抖音作品，请检查公开可播放性或提供本地文件"
                ) from exc
    else:
        info, rows, path = generic(url, tmp, visual)
    if rows:
        refreshed()
        return info, rows, None, None, 0
    size = path.stat().st_size
    if args.no_cache:
        return info, [], path, tracks(path, info), size
    if not path.resolve().is_relative_to(tmp.resolve()):
        raise ValueError("媒体文件位置不正确")
    path, kind = store_media(base, path, info)
    refreshed(path, base.with_suffix("." + kind + ".info"))
    return info, [], path, kind, size


def perform(url, tmp, args):
    visual = bool(args.ocr or args.frames or args.at or args.review)
    info, rows, path, kind, fetched = acquire(url, tmp, args, visual)
    warning = ""
    if not visual and not rows and kind in ("both", "video"):
        rows = embedded(path)
        if not usable_subs(rows, info["seconds"]):
            rows = []
    if rows:
        info["seconds"] = info["seconds"] or max(r[1] for r in rows)
        return {"info": info, "rows": rows, "method": "独立字幕", "bytes": fetched}, []
    if not visual:
        wav = extract_audio(path, tmp / "audio.wav") if kind != "video" else None
        if wav:
            preview = args.quick and not args.export and not args.find

            def emit(row):
                print(f"[{stamp(row[0])}] {row[2]}", flush=True)

            timing = {}
            total, rows = transcribe(
                wav, args.window, preview, emit if args.stream else None, timing
            )
            if args.window and args.window[0] >= total:
                raise ValueError("起点超过音频长度")
            if total + max(1, info["seconds"] * 0.03) < info["seconds"]:
                warning = "警告：音轨短于标称时长，可能不完整"
                if (
                    "://" in url
                    and not args.no_cache
                    and path == key(url).with_suffix("." + kind)
                ):
                    path.unlink(missing_ok=True)
                    path.with_suffix(path.suffix + ".info").unlink(missing_ok=True)
                if not rows:
                    raise RuntimeError(warning)
            info["seconds"] = info["seconds"] or total
            if rows:
                return {
                    "info": info,
                    "rows": rows,
                    "method": "本地语音转写",
                    "timing": timing,
                    "bytes": fetched,
                    "warning": warning,
                    "sampled": bool(preview and total > 600 and not args.window),
                }, []
        warning = "未识别到有效语音，已改为抽样 OCR"
        if kind == "audio" and "://" in url:
            folder = tmp / "visual"
            folder.mkdir()
            _, _, path, kind, size = acquire(url, folder, args, True)
            fetched += size
    if not info["seconds"]:
        import cv2

        cap = cv2.VideoCapture(str(path))
        info["seconds"] = cap.get(cv2.CAP_PROP_FRAME_COUNT) / max(
            1, cap.get(cv2.CAP_PROP_FPS)
        )
        cap.release()
    if args.at:
        times = args.at
    else:
        a, b = args.window or (0, info["seconds"])
        b = min(b, info["seconds"]) if info["seconds"] else b
        if b <= a:
            raise ValueError("画面范围超出视频时长，请核对起止秒数")
        n = max(
            1,
            min(
                3 if args.review else 12 if args.frames else 24, math.ceil((b - a) / 2)
            ),
        )
        times = [round(a + (b - a) * (i + 0.5) / n, 2) for i in range(n)]
    if args.review:
        rows, files = review(
            path,
            times,
            args.review,
            key(url),
            args.refresh,
            search=args.around is not None,
            duration=info["seconds"],
            phrase=args.phrase or "",
        )
    else:
        mode = args.ocr or ("off" if args.frames else ("full" if warning else "bottom"))
        rows, files = scan(path, times, mode, args.frames)
    if not rows and not files:
        raise RuntimeError(
            "未获得文字或画面，请检查时间范围，或用 --review layout 核对画面"
        )
    return {
        "info": info,
        "rows": rows,
        "method": "画面核对"
        if args.review
        else "指定画面"
        if args.frames and not args.ocr
        else "抽样 OCR",
        "bytes": fetched,
        "warning": warning,
    }, files


def main():
    start = time.monotonic()
    p = argparse.ArgumentParser()
    p.add_argument("input", nargs="?")
    p.add_argument("--stream", action="store_true", help="转写时逐段返回全文")
    p.add_argument("--limit", type=int, help="仅显式指定时节选")
    p.add_argument("--part", type=int, nargs=2, help="分段读取全文，页号和每页行数")
    p.add_argument("--review", choices=["auto", "text", "layout", "motion"])
    p.add_argument("--status", action="store_true")
    p.add_argument("--sweep", action="store_true", help="仅清理过期缓存")
    p.add_argument("--phrase", help="按连续口播原话查找时刻，可配合 --review")
    p.add_argument("--occurrence", type=int, default=1, help="选择第几处匹配")
    p.add_argument("--around", type=float, help="从指定秒数前后两秒搜索关键帧")
    p.add_argument("--window", type=float, nargs=2)
    p.add_argument("--at", type=float, nargs="+")
    p.add_argument("--ocr", choices=["bottom", "full"])
    p.add_argument("--frames", type=Path)
    p.add_argument("--export", type=Path)
    p.add_argument("--find", help="显示关键字附近的片段")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--quick", action="store_true", help="超过十分钟的音频抽样预览")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--purge", action="store_true")
    args = p.parse_args()
    if args.around is not None and (
        not args.review or args.around < 0 or not math.isfinite(args.around)
    ):
        p.error("--around 需要 --review 及非负秒数")
    if (
        sum(
            bool(i)
            for i in (args.at, args.window, args.phrase, args.around is not None)
        )
        > 1
    ):
        p.error("请选择一种定位方式")
    if args.phrase and (
        args.quick
        or args.no_cache
        or args.occurrence < 1
        or args.stream
        or args.export
        or args.ocr
        or args.frames
    ):
        p.error(
            "--phrase 需要全文缓存，核对画面请搭配 --review，不支持预览、导出或流式处理"
        )
    if args.stream and (
        args.quick or args.limit or args.find or args.part or args.window
    ):
        p.error("--stream 仅用于连续读取全文")
    if args.review and (
        args.frames
        or args.ocr
        or args.no_cache
        or not (args.at or args.window or args.phrase or args.around is not None)
    ):
        p.error(
            "--review 需要 --at、--around、--phrase 或 --window，不能与 --frames、--ocr 或 --no-cache 同用"
        )
    if args.review and args.at and len(args.at) > 4:
        p.error("每次核对至多四帧")
    if args.part and min(args.part) < 1:
        p.error("页号和行数均从 1 开始")
    if args.window and args.export:
        p.error("请单独导出全文")
    if args.at and args.window:
        p.error("请选择时间点或时间范围")
    if (
        (args.limit is not None and args.limit < 100)
        or (args.window and not 0 <= args.window[0] < args.window[1] < math.inf)
        or (
            args.at
            and (
                len(args.at) > 32 or any(t < 0 or not math.isfinite(t) for t in args.at)
            )
        )
    ):
        p.error("检查时间、字数或采样数量")
    sweep(args.purge)
    if args.status:
        print(stats(CACHE))
        if not args.input:
            return
    if args.sweep:
        return
    if not args.input:
        if args.purge:
            return
        p.error("需要链接或文件")
    url = canonical(args.input)
    original = key(url)
    alias = original.with_suffix(".alias")
    clean = None
    if not args.no_cache and not args.refresh:
        target = load(alias)
        if isinstance(target, str) and re.fullmatch(
            r"https://www\.douyin\.com/video/\d{12,24}", target
        ):
            clean = target
    if clean is None:
        clean = resolve(url) if url.startswith("https://v.douyin.com/") else url
        if clean != url and not args.no_cache and load(alias) != clean:
            save(alias, clean)
    if args.no_cache:
        return run(clean, args, start)
    try:
        with lease(key(clean)):
            return run(clean, args, start)
    finally:
        cleanup(CACHE, False)


def run(url, args, start):
    if args.phrase:
        transcript = load_transcript(key(url))
        if not transcript or transcript.get("sampled") or args.refresh:
            from copy import copy

            normal = copy(args)
            normal.review = normal.phrase = None
            with job() as stage:
                transcript, _ = perform(url, stage, normal)
            args.refresh = normal.refresh
            if transcript["method"] not in (
                "独立字幕",
                "本地语音转写",
            ) or transcript.get("warning"):
                raise RuntimeError("缺少完整口播，改用 --around 秒数查看")
            remember(key(url), transcript)
        hits = locate(transcript, args.phrase)
        if args.occurrence > len(hits):
            raise ValueError(f"只有 {len(hits)} 处匹配")
        t, method = hits[args.occurrence - 1]
        print(f"口播定位 {t:g}s（{method}，第 {args.occurrence}/{len(hits)} 处）")
        if not args.review:
            print(" ".join(f"{t:g}s" for t, _ in hits))
            return
        args.around = t
    if args.around is not None:
        args.at = [args.around]
    doc = cached(key(url), args)
    if doc:
        present(doc, args, True, start)
        return
    with job() as stage:
        doc, files = perform(url, stage, args)
    if (
        not args.no_cache
        and not args.window
        and doc["method"] in ("独立字幕", "本地语音转写")
        and not doc.get("warning")
    ):
        remember(key(url), doc)
    doc["reused"] = (
        not doc.get("bytes") and "://" in url and doc["method"] != "独立字幕"
    )
    present(doc, args, False, start, files)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - suppress signed URLs in CLI tracebacks
        msg = re.sub(r"https?://\S+", "[URL]", str(exc)).splitlines()
        print(
            "读取失败", type(exc).__name__, msg[0][:160] if msg else "", file=sys.stderr
        )
        sys.exit(1)
