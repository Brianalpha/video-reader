"""Full transcript first, with targeted visual review and 24h local caching."""

import argparse
import hashlib
import math
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from copy import copy
from pathlib import Path

from media import embedded, extract_audio
from settings import HOME
from source import canonical, decode, douyin, generic, get_bytes, resolve, usable_subs
from speech import models, transcribe
from storage import (
    TTL,
    cleanup,
    lease,
    load,
    pick,
    probe,
    publish,
    save,
    stats,
    store_media,
    tracks,
)
from timeline import gaps, intervals, window_rows
from visual import cues, gap_scan, locate, review, scan

CACHE = HOME / "cache"
JOBS = HOME / "jobs"


def stamp(t):
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def key(url):
    if "://" not in url:
        st = Path(url).stat()
        url_stamp = 0
        for ext in (
            tag + sfx for tag in ("", ".zh", ".en") for sfx in (".srt", ".vtt", ".ass")
        ):
            side = Path(url).with_suffix(ext)
            if side.exists():
                url_stamp += side.stat().st_mtime_ns
        url += str(url_stamp)
        url += f" {st.st_size} {st.st_mtime_ns}"
    return CACHE / (hashlib.sha256(("v2 " + url).encode()).hexdigest() + ".json")


def job_signature(folder):
    return ("video-reader/job/v1/" + folder.name).encode("ascii")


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
                and re.fullmatch(r"job-[a-z0-9_]{8}", f.name)
                and f.resolve().parent == JOBS.resolve()
                and time.time() - f.stat().st_mtime > TTL
                and not (f / ".owner").is_symlink()
                and (f / ".owner").stat().st_size == len(job_signature(f))
                and (f / ".owner").read_bytes() == job_signature(f)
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
        (folder / ".owner").write_bytes(job_signature(folder))
        with (folder / ".active").open("xb"):
            # Keep browser profiles and interrupted model downloads inside this job.
            env = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR")}
            previous = tempfile.tempdir
            try:
                tempfile.tempdir = str(folder)
                os.environ.update(dict.fromkeys(env, str(folder)))
                yield folder
            finally:
                tempfile.tempdir = previous
                for name, value in env.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value


def remember(f, doc):
    save(f, doc)


def load_transcript(f, policy="auto"):
    doc = load(f)
    if not isinstance(doc, dict) or doc.get("policy", "auto") != policy:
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
    doc = load_transcript(f, args.policy)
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
        rows = window_rows(doc, a, b)
        if doc.get("timing") and not rows:
            print("该窗口没有匹配的口播词元，必要时按秒核对画面")
        elif (
            not doc.get("timing")
            and doc["method"] in ("独立字幕", "本地语音转写")
            and rows
        ):
            print("只有分段时间，含与窗口相交的上下文")
    if args.find:
        matches = {
            j
            for i, (_, _, s) in enumerate(rows)
            if args.find.casefold() in s.casefold()
            for j in (i - 1, i, i + 1)
        }
        rows = [r for i, r in enumerate(rows) if i in matches]

    def line_time(a):
        offsets = doc.get("timing", {}).get(str(a))
        return offsets[0][2] if offsets else a

    if args.export:
        with args.export.open("x", encoding="utf8") as w:
            for a, b, s in doc["rows"]:
                w.write(f"[{stamp(line_time(a))}] {s}\n")
    print(
        f"{info.get('author', '')} {info.get('title', '')} | {stamp(round(info['seconds']))} | {doc['method']} | {'文本缓存' if hit else '媒体缓存' if doc.get('reused') else str(doc.get('bytes', 0)) + ' B'} | {time.monotonic() - start:.2f}s"
    )
    if info.get("caption") and doc["method"] == "独立字幕":
        print(info["caption"])
    if doc.get("sampled"):
        print("长视频快速预览，抽取全程分布的 12 段，未覆盖全部内容")
    if info.get("caption_note"):
        print(info["caption_note"])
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

    lines = [f"[{stamp(line_time(a))}] {s}" for a, b, s in rows]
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
    elif not files and not any(
        (not args.find or args.find.casefold() in s.casefold())
        and (not args.window or args.window[0] <= t < args.window[1])
        for t, _, s in doc.get("screen", [])
    ):
        print("没有匹配片段" if args.find else "此范围未获得可用文字")
    if doc["method"] in ("独立字幕", "本地语音转写"):
        timing = doc.get("timing")
        if (
            not args.window
            and not args.find
            and not doc.get("sampled")
            and (not args.part or args.part[0] == 1)
        ):
            missing = gaps(doc)
            if missing:
                gap_seconds = sum(b - a for a, b in missing)
                print(
                    f"无转写文字 ≥8秒共 {len(missing)} 处，合计约 {gap_seconds:.1f} 秒（{'词元' if timing else '分段'}估算）",
                    " ".join(f"{a:g}–{b:g}s" for a, b in distributed(missing, 6)),
                )
        hints = cues(rows, timing if not args.window else None)
        if hints:
            print(
                "候选核对时间（估算秒数）",
                " ".join(f"{t:g}s/{mode}" for t, mode in hints[:12]),
            )
    if not args.part or args.part[0] == 1:
        for t, _, text in doc.get("screen", []):
            if (not args.find or args.find.casefold() in text.casefold()) and (
                not args.window or args.window[0] <= t < args.window[1]
            ):
                print(f"[画面 OCR {t:g}s] {text}")
        if not args.window and not args.find:
            if doc.get("visual_note"):
                print(doc["visual_note"])
            if doc.get("suggest"):
                print(
                    "可用 --review layout --at 核对",
                    " ".join(f"{t:g}" for t in doc["suggest"]),
                )
    for f in files:
        print(f)


def acquire(url, tmp, args, visual):
    base = args.base
    policy = args.policy
    if "://" not in url:
        path = Path(url)
        kind, seconds = probe(path)
        info = {"title": path.stem, "author": "", "seconds": seconds, "chapters": []}
        if not visual and policy != "asr":
            if policy in ("zh", "en"):
                suffixes = [f".{policy}", ""]
            elif policy == "auto":
                suffixes = [".zh", "", ".en"]
            else:
                suffixes = [""]
            for tag in suffixes:
                for ext in (".srt", ".vtt", ".ass"):
                    side = path.with_suffix(tag + ext)
                    if not side.is_file():
                        continue
                    try:
                        rows = decode(side.read_text("utf-8-sig"), ext[1:])
                    except (
                        ValueError,
                        OSError,
                        IndexError,
                        KeyError,
                        TypeError,
                        AttributeError,
                    ):
                        continue
                    if usable_subs(rows, seconds):
                        info["caption"] = "外挂字幕 · " + (tag[1:] or "语言未标注")
                        if not seconds:
                            info["caption"] += "，媒体时长未知，覆盖未核实"
                        return info, rows, path, None, 0
        return info, [], path, kind or "both", 0

    hit = None if args.no_cache else pick(base, visual)
    if hit:
        path, info, kind = hit
        if (
            visual
            or policy == "asr"
            or info.get("checked", "auto" if kind == "audio" else None) == policy
        ):
            return info, [], path, kind, 0

    if visual and getattr(args, "video_source", None):
        # Short-lived playback URLs stay in this invocation, never in cache metadata.
        info, headers, video = args.video_source
        try:
            path = get_bytes(video, headers, tmp / "source.mp4")
            return accept_media(args, tmp, path, info)
        except (RuntimeError, ValueError, OSError):
            # Retry a fresh lookup if these playback URLs have expired.
            pass
    opts = {"language": policy} if policy != "auto" else {}

    def fallback():
        if hit:
            return generic(url, tmp, visual, captions_only=True, **opts)
        return generic(url, tmp, visual, **opts)

    from yt_dlp.utils import DownloadError

    failures = (
        DownloadError,
        RuntimeError,
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
    )
    try:
        if url.startswith("https://www.douyin.com/video/"):
            from playwright.sync_api import Error as BrowserError

            try:
                info, rows, headers, audio, video = douyin(url, visual, **opts)
                if not visual and video:
                    args.video_source = (info.copy(), headers, video)
                if not rows and not hit:
                    path = get_bytes(
                        video if visual else audio + video, headers, tmp / "source.mp4"
                    )
            except (*failures, BrowserError) as exc:
                if hit:
                    raise RuntimeError("未能复查平台字幕") from exc
                try:
                    info, rows, path = fallback()
                except failures:
                    raise RuntimeError(
                        "未能读取抖音作品，请检查公开可播放性或提供本地文件"
                    ) from exc
        else:
            info, rows, path = fallback()
    except failures:
        if not hit:
            raise
        path, info, kind = hit
        info["caption_note"] = "平台字幕复查失败，使用已有媒体"
        return info, [], path, kind, 0
    if rows:
        return info, rows, None, None, 0
    if hit:
        path, info, kind = hit
        info["checked"] = policy
        meta = base.with_suffix("." + kind + ".info")
        # This update records a caption lookup, not a new media download.
        last_write = meta.stat().st_mtime_ns
        save(meta, info)
        os.utime(meta, ns=(last_write, last_write))
        return info, [], path, kind, 0
    if not visual:
        info["checked"] = policy
    return accept_media(args, tmp, path, info)


def accept_media(args, tmp, path, info):
    base = args.base
    size = path.stat().st_size
    if not path.resolve().is_relative_to(tmp.resolve()):
        raise ValueError("媒体文件位置不正确")
    if args.no_cache:
        kind = tracks(path, info)
        if not kind:
            raise RuntimeError("媒体没有可解码的音轨或画面")
        return info, [], path, kind, size
    path, kind = store_media(base, path, info)
    return info, [], path, kind, size


def recognize(path, tmp, info, args):
    duration = info["seconds"]
    preview = args.quick and not args.export and not args.find and not args.window
    parts = intervals(duration, args.window, preview)
    engines = models() if len(parts) > 1 else None
    timing = {}
    rows = []
    total = 0
    clipped = False

    def emit(row):
        start = timing[str(row[0])][0][2] if str(row[0]) in timing else row[0]
        print(f"[{stamp(start)}] {row[2]}", flush=True)

    for part in parts:
        wav = extract_audio(path, tmp / "audio.wav", part)
        origin = part[0] if part else 0
        length, batch = transcribe(
            wav,
            None,
            preview and not part,
            emit if args.stream else None,
            timing,
            origin=origin,
            engines=engines,
        )
        rows.extend(batch)
        total = origin + length
        if part and length + max(0.3, 0.005 * (part[1] - origin)) < part[1] - origin:
            clipped = True
    if not duration:
        info["seconds"] = total
    return rows, timing, clipped, bool(preview and info["seconds"] > 600)


def supplement(doc, url, tmp, args, path, kind):
    if args.window or args.quick or doc.get("incomplete") or args.phrase:
        return
    holes = gaps(doc)
    if not holes:
        return
    # Inspect only a bounded subset, leaving speech and OCR as separate evidence.
    targets = sorted(sorted(holes, key=lambda ab: ab[1] - ab[0], reverse=True)[:4])
    doc["suggest"] = [round((a + b) / 2, 2) for a, b in targets[:3]]
    if kind == "audio" and "://" not in url:
        doc.pop("suggest")
        return
    try:
        if path is None or kind == "audio":
            if "://" not in url:
                return
            folder = tmp / "visual"
            folder.mkdir(exist_ok=True)
            _, _, path, kind, size = acquire(url, folder, args, True)
            doc["bytes"] = doc.get("bytes", 0) + size
        screen, suggest = gap_scan(path, targets, None if args.no_cache else args.base)
        doc["screen"] = screen
        doc["suggest"] = suggest
        doc["visual_note"] = "空档画面仅抽样，OCR 不属于口播"
    except Exception as exc:  # noqa: BLE001
        # Supplemental evidence must never discard a successful transcript.
        doc["visual_note"] = f"空档画面未能核对（{type(exc).__name__}）"


def perform(url, tmp, args):
    visual = bool(args.ocr or args.frames or args.at or args.review)
    info, rows, path, kind, fetched = acquire(url, tmp, args, visual)
    warning = ""
    if not visual and not rows and kind in ("both", "video") and args.policy != "asr":
        rows = embedded(path, info, args.language)
        if not usable_subs(rows, info["seconds"]):
            rows = []
    if rows:
        info["seconds"] = info["seconds"] or max(r[1] for r in rows)
        doc = {"info": info, "rows": rows, "method": "独立字幕", "bytes": fetched}
        supplement(doc, url, tmp, args, path, kind)
        return doc, []
    if not visual:
        if kind != "video":
            rows, timing, clipped, sampled = recognize(path, tmp, info, args)
            if clipped:
                warning = "警告：音轨短于所请求的时间范围，可能不完整"
                if not rows and not args.window:
                    raise RuntimeError(warning)
            if rows:
                doc = {
                    "info": info,
                    "rows": rows,
                    "method": "本地语音转写",
                    "timing": timing,
                    "bytes": fetched,
                    "warning": warning,
                    "incomplete": clipped,
                    "sampled": sampled,
                }
                supplement(doc, url, tmp, args, path, kind)
                return doc, []
        if kind == "video":
            reason = (
                "只获取到画面，未验证原视频是否有音轨"
                if "://" in url
                else "文件没有音轨"
            )
        else:
            reason = "未识别到有效语音"
        if args.asr:
            raise RuntimeError(reason)
        warning = "；".join(filter(None, [warning, reason + "，已改为抽样 OCR"]))
        if kind == "audio" and "://" in url:
            folder = tmp / "visual"
            folder.mkdir()
            _, _, path, kind, size = acquire(url, folder, args, True)
            fetched += size
        elif kind == "audio":
            raise RuntimeError(reason + "，音频文件无画面可检查")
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
            args.base,
            args.refresh,
            search=args.around is not None,
            duration=info["seconds"],
            phrase=args.phrase or "",
            dense=args.dense,
        )
    else:
        mode = args.ocr or ("off" if args.frames else ("full" if warning else "bottom"))
        rows, files = scan(
            path, times, mode, args.frames, None if args.no_cache else args.base
        )
    if not rows and not files and visual:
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
        "suggest": distributed(times, 3) if not visual else [],
        "incomplete": bool(
            not visual and (kind == "video" and "://" in url or "音轨短于" in warning)
        ),
        "automatic": not visual and not args.quick,
    }, files


def main():
    start = time.monotonic()
    p = argparse.ArgumentParser()
    p.add_argument("input", nargs="?")
    p.add_argument(
        "--timeline",
        action="store_true",
        help="按需扫描全片，合并口播、画面变化和已缓存的视觉证据",
    )
    p.add_argument(
        "--remember-frame", type=Path, help="为 --review 原帧记录已核实的视觉描述"
    )
    p.add_argument("--agent", help="视觉描述来源")
    p.add_argument("--note", help="实际看图所得描述，最多 600 字")
    p.add_argument("--stream", action="store_true", help="转写时逐段返回全文")
    p.add_argument("--limit", type=int, help="仅显式指定时节选")
    p.add_argument("--part", type=int, nargs=2, help="分段读取全文，页号和每页行数")
    p.add_argument("--review", choices=["auto", "text", "layout", "motion"])
    p.add_argument("--status", action="store_true")
    p.add_argument("--sweep", action="store_true", help="仅清理过期缓存")
    p.add_argument("--phrase", help="按连续口播原话查找时刻，可配合 --review")
    p.add_argument("--occurrence", type=int, default=1, help="选择第几处匹配")
    p.add_argument(
        "--dense", action="store_true", help="短暂画面按 0.25 秒间隔加密搜索"
    )
    p.add_argument("--around", type=float, help="从指定秒数前后两秒搜索关键帧")
    p.add_argument("--window", type=float, nargs=2)
    p.add_argument("--at", type=float, nargs="+")
    p.add_argument("--ocr", choices=["bottom", "full"])
    p.add_argument("--frames", type=Path)
    p.add_argument("--export", type=Path)
    p.add_argument("--find", help="显示关键字附近的片段")
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--language",
        choices=("auto", "zh", "en", "original"),
        default="auto",
        help="字幕语言偏好",
    )
    group.add_argument("--asr", action="store_true", help="跳过字幕，使用本地语音识别")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--quick", action="store_true", help="超过十分钟的音频抽样预览")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--purge", action="store_true")
    args = p.parse_args()
    args.policy = "asr" if args.asr else args.language
    if (
        args.timeline
        or args.remember_frame
        or args.agent is not None
        or args.note is not None
    ):
        if any(
            (
                args.quick,
                args.stream,
                args.limit is not None,
                args.at,
                args.phrase,
                args.around is not None,
                args.dense,
                args.ocr,
                args.review,
                args.frames,
                args.export,
                args.no_cache,
                args.status,
                args.sweep,
                args.purge,
            )
        ):
            p.error("时间线和视觉描述请单独调用，需启用缓存")
        if args.timeline:
            if args.remember_frame or args.agent is not None or args.note is not None:
                p.error("写入视觉描述后另行查询时间线")
        elif (
            not args.remember_frame
            or not args.agent
            or not args.note
            or args.refresh
            or args.find
            or args.part
            or args.window
        ):
            p.error("请单独使用 --remember-frame 原帧 --agent 来源 --note 描述")
    if args.export and args.export.exists():
        p.error("导出文件已存在，请指定新文件")
    if args.dense and (not args.review or not (args.phrase or args.around is not None)):
        p.error("--dense 需要 --review 及 --around 或 --phrase")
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
    for dest in (args.export, args.frames):
        if dest and any(
            dest.resolve().is_relative_to(d.resolve())
            for d in (CACHE, JOBS, HOME / "tmp")
        ):
            p.error("请将导出保存到缓存和临时目录以外的位置")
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
    base = key(clean)
    args.base = base
    if args.no_cache:
        return run(clean, args, start)
    try:
        with lease(base):
            if args.refresh:
                # Keep the old generation readable until every requested step succeeds.
                with job() as stage:
                    args.base = stage / base.name
                    args.refresh = False
                    args.destination = base
                    run(clean, args, start)
            else:
                run(clean, args, start)
        if clean != url and load(alias) != clean:
            save(alias, clean)
    finally:
        cleanup(CACHE, False)


def finish_refresh(args, files=()):
    dest = getattr(args, "destination", None)
    if dest:
        if any(args.base.parent.glob(args.base.stem + ".*")):
            publish(args.base, dest)
        return [str(dest.parent / Path(f).name) for f in files]
    return files


def show_timeline(url, text_key, args):
    from storyboard import cached_index, display, index_video

    doc = load_transcript(text_key, args.policy)
    if not doc or doc.get("sampled"):
        normal = copy(args)
        normal.timeline = False
        normal.window = normal.find = normal.part = None
        with job() as stage:
            doc, _ = perform(url, stage, normal)
        args.video_source = getattr(normal, "video_source", None)
        if doc.get("incomplete") and getattr(args, "destination", None):
            raise RuntimeError("刷新结果不完整，已保留原缓存")
        if not doc.get("incomplete") and not doc["info"].get("caption_note"):
            doc["policy"] = args.policy
            remember(text_key, doc)
    if "://" in url:
        media = pick(args.base, True)
        path = media[0] if media else None
    else:
        path = Path(url)
    index = cached_index(args.base, path)
    hit = index is not None
    if not hit:
        with job() as stage:
            info, _, path, kind, _ = acquire(url, stage, args, True)
            if not path or kind == "audio":
                raise ValueError("没有可供扫描的视频画面")
            index = index_video(args.base, path, info["seconds"])
    finish_refresh(args)
    display(getattr(args, "destination", args.base), doc, index, hit, args)


def run(url, args, start):
    text_key = (
        args.base
        if args.policy == "auto"
        else args.base.with_suffix(f".{args.policy}.json")
    )
    if args.remember_frame:
        from storyboard import remember_frame

        return remember_frame(args.base, args.remember_frame, args.agent, args.note)
    if args.timeline:
        return show_timeline(url, text_key, args)
    if args.phrase:
        transcript = load_transcript(text_key, args.policy)
        if not transcript or transcript.get("sampled") or args.refresh:
            normal = copy(args)
            normal.review = normal.phrase = None
            with job() as stage:
                transcript, _ = perform(url, stage, normal)
            args.video_source = getattr(normal, "video_source", None)
            if transcript["method"] not in (
                "独立字幕",
                "本地语音转写",
            ) or transcript.get("warning"):
                raise RuntimeError("缺少完整口播，改用 --around 秒数查看")
            transcript["policy"] = args.policy
            remember(text_key, transcript)
        if transcript["method"] == "抽样 OCR":
            raise ValueError("仅有抽样 OCR，没有口播时间，请用 --around 或 --at")
        hits = locate(transcript, args.phrase)
        if args.occurrence > len(hits):
            raise ValueError(f"只有 {len(hits)} 处匹配")
        t, method = hits[args.occurrence - 1]
        print(f"口播定位 {t:g}s（{method}，第 {args.occurrence}/{len(hits)} 处）")
        if not args.review:
            finish_refresh(args)
            print(" ".join(f"{t:g}s" for t, _ in hits))
            return
        args.around = t
    if args.around is not None:
        args.at = [args.around]
    doc = cached(text_key, args)
    if (
        doc
        and args.window
        and not args.asr
        and not (doc["method"] == "抽样 OCR" and not doc["rows"])
        and not window_rows(doc, *args.window)
        and not args.find
        and not any(
            args.window[0] <= row[0] < args.window[1] for row in doc.get("screen", [])
        )
    ):
        # No spoken words in this window. Don't repeat ASR or quote adjacent speech.
        visual = copy(args)
        visual.ocr = "full"
        try:
            with job() as stage:
                extra, files = perform(url, stage, visual)
            print("该窗口未匹配到口播，以下为画面抽样")
            present(extra, visual, False, start, files)
            return
        except (RuntimeError, ValueError, OSError):
            print("该窗口无匹配文字，未能从画面补充")
    if doc:
        if (
            not args.window
            and not args.quick
            and not doc.get("visual_note")
            and gaps(doc)
            and "://" in url
        ):
            with job() as stage:
                supplement(doc, url, stage, args, None, None)
            if "screen" in doc:
                original_time = text_key.stat().st_mtime_ns
                save(text_key, doc)
                os.utime(text_key, ns=(original_time, original_time))
        present(doc, args, True, start)
        return
    with job() as stage:
        doc, files = perform(url, stage, args)
    if (
        not args.no_cache
        and not args.window
        and (doc["method"] in ("独立字幕", "本地语音转写") or doc.get("automatic"))
        and not doc.get("incomplete")
        and not doc["info"].get("caption_note")
    ):
        doc["policy"] = args.policy
        remember(text_key, doc)
    doc["reused"] = (
        not doc.get("bytes") and "://" in url and doc["method"] != "独立字幕"
    )
    if doc.get("incomplete") and getattr(args, "destination", None):
        raise RuntimeError("刷新结果不完整，已保留原缓存")
    files = finish_refresh(args, files)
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
