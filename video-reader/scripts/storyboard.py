"""Optional visual index and frame-linked observations. No model or network calls."""

import hashlib
import re
import subprocess
from pathlib import Path

from media import ffmpeg_path
from storage import fresh, load, save
from timeline import window_rows


def detect(path, duration):
    """Sample by presentation time (also for variable frame rate), constant frame memory."""
    import numpy as np

    cmd = [
        ffmpeg_path(),
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "file,pipe",
        "-threads",
        "3",
        "-i",
        str(path),
        "-map",
        "0:V:0",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        "fps=2:round=up:start_time=0,scale=160:96:flags=area",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    events = [[0, "起始画面"]]
    count = 0
    previous = None
    size = 160 * 96 * 3
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        try:
            while data := proc.stdout.read(size):
                if len(data) != size:
                    raise RuntimeError("画面解码不完整")
                current = (
                    np.frombuffer(data, np.uint8).reshape(96, 160, 3).astype(np.int16)
                )
                if previous is not None:
                    # RGB catches color changes even at equal luminance. A local
                    # threshold catches smaller edits on otherwise static slides.
                    mask = np.abs(current - previous).max(axis=2) >= 28
                    fraction = mask.mean()
                    local = mask.reshape(6, 16, 10, 16).mean(axis=(1, 3)).max()
                    t = count / 2
                    if fraction >= 0.15:
                        events.append([t, "大范围变化"])
                    elif (
                        fraction >= 0.015 or (fraction >= 0.002 and local >= 0.12)
                    ) and (t - events[-1][0] >= 1 or len(events) == 1):
                        events.append([t, "局部变化"])
                previous = current
                count += 1
        finally:
            proc.stdout.close()
            if proc.wait():
                raise RuntimeError("全片扫描失败，请核对视频编码或文件完整性")
    if not count or (duration and count / 2 + 1 < duration):
        raise RuntimeError("视频画面缺失或短于标称时长，未保存不完整的扫描")
    return {"samples": count, "events": events}


def signature(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def cached_index(base, path):
    # A downloaded stream may be evicted before its much smaller index.
    result = load(base.with_suffix(".scenes"))
    if (
        isinstance(result, dict)
        and result.get("version") == 1
        and result.get("events")
        and result.get("samples")
        and isinstance(result.get("source"), list)
        and len(result["source"]) == 2
        and (path is None or result["source"] == signature(path))
    ):
        return result


def index_video(base, path, duration):
    target = base.with_suffix(".scenes")
    source = signature(path)
    result = detect(path, duration)
    if signature(path) != source:
        raise RuntimeError("扫描期间视频发生变化，请重新读取")
    result.update(source=source, version=1)
    save(target, result)
    return result


def digest(frame):
    with frame.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def remember_frame(base, path, agent, note):
    frame = Path(path)
    if (
        frame.is_symlink()
        or frame.parent.resolve() != base.parent.resolve()
        or not re.fullmatch(base.stem + r"\.(direct|auto|text)-\d+\.jpg", frame.name)
        or not fresh(frame)
        or not fresh(frame.with_suffix(".ocr"))
    ):
        raise ValueError("请提供本作品 --review 返回的有效原帧路径")
    if not re.fullmatch(r"[\w. /-]{1,60}", agent) or not agent.strip():
        raise ValueError("请注明简短的 Agent 或模型名")
    note = " ".join(note.split())
    if not 1 <= len(note) <= 600:
        raise ValueError("描述需为 1 到 600 字")
    target = frame.with_suffix(".vision")
    observation = {"agent": agent, "note": note, "sha256": digest(frame)}
    save(target, observation)
    print("已记录视觉描述", frame.name, agent)


def evidence(base, source_time):
    for meta in base.parent.glob(base.stem + ".*.ocr"):
        match = re.fullmatch(
            r"\.(direct|auto|text|scan-full|scan-bottom)-(\d+)\.ocr",
            meta.name[len(base.stem) :],
        )
        if not match or meta.is_symlink() or not fresh(meta):
            continue
        mode, ms = match.groups()
        t = int(ms) / 1000
        result = load(meta)
        if not isinstance(result, dict):
            continue
        if mode.startswith("scan-"):
            if result.get("source") == source_time and result.get("lines"):
                yield t, "画面 OCR", " ".join(result["lines"])[:520]
            continue
        frame = meta.with_suffix(".jpg")
        if (
            frame.is_symlink()
            or not fresh(frame)
            or frame.stat().st_mtime_ns < source_time
        ):
            continue
        if result.get("text"):
            yield (
                t,
                "画面 OCR·待核实" if result.get("reason") else "画面 OCR",
                result["text"],
            )
        obs = load(meta.with_suffix(".vision"))
        if isinstance(obs, dict) and obs.get("sha256") == digest(frame):
            yield (
                t,
                f"视觉描述·{obs['agent']}·{frame.name.split('.', 1)[1]}",
                obs["note"],
            )


def display(base, doc, index, hit, args):
    count = index["samples"]
    print(
        f"多模态时间线 | {'扫描缓存' if hit else '全片扫描'} | 2 帧/秒，共 {count} 帧 | "
        "变化为抽样候选，可能漏掉短暂或细微变化"
    )
    for msg in (
        doc["info"].get("caption"),
        doc["info"].get("caption_note"),
        doc.get("warning"),
    ):
        if msg:
            print(msg)
    start, end = args.window or (0, float("inf"))
    rows = window_rows(doc, start, end) if args.window else doc["rows"]
    method = "画面 OCR" if doc["method"] == "抽样 OCR" else doc["method"]
    items = [(a, method, s) for a, _, s in rows]
    visual = [(t, "画面变化", label) for t, label in index["events"]]
    visual.extend(evidence(base, index["source"][1]))
    visual.extend((t, "画面 OCR", text) for t, _, text in doc.get("screen", []))
    visual.extend((t, "章节", name) for t, name in doc["info"].get("chapters", []))
    items.extend(item for item in visual if start <= item[0] < end)
    items = sorted(set(items))
    if args.find:
        items = [item for item in items if args.find.casefold() in item[2].casefold()]
    page, size = args.part or (1, 80)
    print(
        f"第 {page}/{max(1, (len(items) + size - 1) // size)} 页，共 {len(items)} 条，"
        f"每页 {size} 条；可用 --part 分页，--review layout --at 秒数核对"
    )
    for t, label, text in items[(page - 1) * size : page * size]:
        print(f"[{t:.3f}s] [{label}] {text}")
