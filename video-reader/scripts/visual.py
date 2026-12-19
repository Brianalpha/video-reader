"""On-demand OCR and sparse visual evidence."""

import difflib
import re
import subprocess
import unicodedata

from media import ffmpeg_path


def frame(path, t):
    import cv2
    import numpy as np

    cmd = [
        ffmpeg_path(),
        "-nostdin",
        "-protocol_whitelist",
        "file,pipe",
        "-v",
        "error",
        "-ss",
        str(t),
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-vf",
        r"scale=min(1080\,iw):-2",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "3",
        "-",
    ]
    p = subprocess.run(cmd, check=False, capture_output=True, timeout=20)
    if p.stdout:
        return cv2.imdecode(np.frombuffer(p.stdout, np.uint8), cv2.IMREAD_COLOR)


def scan(path, times, mode, out=None, base=None):
    import cv2

    from storage import load, save

    engine = None
    source_time = path.stat().st_mtime_ns if base else None
    rows = []
    files = []
    last = []
    previous = None
    for t in times:
        cache = (
            base.with_suffix(f".scan-{mode}-{round(1000 * t)}.ocr")
            if base and mode != "off"
            else None
        )
        result = load(cache) if cache else None
        lines = (
            result.get("lines")
            if result and result.get("source") == source_time
            else None
        )
        if lines is None or out:
            im = frame(path, t)
            if im is None:
                continue
            if out:
                out.mkdir(parents=True, exist_ok=True)
                dest = out / f"frame-{t:.2f}.jpg"
                with dest.open("xb") as f:
                    f.write(cv2.imencode(".jpg", im)[1].tobytes())
                files.append(str(dest.resolve()))
            if mode == "off":
                continue
            if lines is None:
                if mode == "bottom":
                    im = im[int(im.shape[0] * 0.65) :]
                gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
                if (
                    previous is not None
                    and gray.shape == previous.shape
                    and cv2.norm(previous, gray, cv2.NORM_INF) < 3
                ):
                    lines = last
                else:
                    if engine is None:
                        from rapidocr_onnxruntime import RapidOCR

                        engine = RapidOCR(
                            intra_op_num_threads=3, inter_op_num_threads=1
                        )
                    found, _ = engine(im, use_cls=False)
                    lines = [
                        s.strip()
                        for box, s, score in found or []
                        if float(score) >= 0.65 and s.strip()
                    ]
                previous = gray
                if cache:
                    save(cache, {"source": source_time, "lines": lines})
            else:
                previous = None
        else:
            previous = None
        # A single character can invert a result or change a command.
        changed = [s for s in lines if s not in last]
        if changed:
            rows.append([t, t + 0.5, " ".join(changed)[:520]])
        last = lines
    return rows, files


PATTERNS = [
    (
        "motion",
        r"环绕.{0,6}旋转|运动轨迹|看.{0,4}(?:动画|转场|动作)|如何移动|怎么移动|旋转方向|看.{0,3}动效",
    ),
    (
        "layout",
        r"图表|折线图|饼图|柱状图|散点图|曲线|趋势图|流程图|这张图|这幅图|这幅画|看.{0,4}(?:画面|成片|效果|对比)|点击这里|as you can see|this (?:graph|chart|diagram)",
    ),
    (
        "text",
        r"输入.{0,7}(?:命令|指令|code)|屏幕上.{0,5}(?:代码|数字|文字)|这行代码|这条命令|这个参数",
    ),
]


def anchor(row, start, stop, timing):
    a, b, text = row
    matches = [
        t for i, j, t in (timing or {}).get(str(a), []) if i < stop and j > start
    ]
    if matches:
        return round((matches[0] + matches[-1]) / 2, 3), "词元"
    return round(a + (b - a) * (start + stop) / (2 * max(1, len(text))), 3), "段内估算"


def cues(rows, timing=None):
    hits = []
    for row in rows:
        for kind, pattern in PATTERNS:
            for m in re.finditer(pattern, row[2], flags=re.IGNORECASE):
                t, _ = anchor(row, *m.span(), timing)
                if not any(abs(t - prev) < 1.2 and kind == k for prev, k in hits[-6:]):
                    hits.append((round(t, 2), kind))
    return sorted(hits)


def locate(doc, phrase):
    # Preserve operators, decimal points and option prefixes. Prefer verbatim hits.
    chars = []
    mapping = []
    for row in doc["rows"]:
        if chars:
            chars.append(" ")
            mapping.append((row, 0))
        for i, c in enumerate(row[2]):
            for ch in unicodedata.normalize("NFKC", c).casefold():
                chars.append(ch)
                mapping.append((row, i))
    text = "".join(chars)
    needle = unicodedata.normalize("NFKC", phrase).casefold().strip()
    if not needle or not any(c.isalnum() for c in needle):
        raise ValueError("请提供一小段转写中的原话")
    left_guard = r"(?<![a-z0-9_+#.-])" if needle[0].isascii() else ""
    right_guard = r"(?![a-z0-9_+#]|\.\d)" if needle[-1].isascii() else ""
    patterns = [
        re.escape(needle),
        r"[\s,、]*".join(re.escape(c) for c in needle if not c.isspace()),
    ]
    for pattern in patterns:
        hits = []
        for m in re.finditer(left_guard + pattern + right_guard, text):
            left, i = mapping[m.start()]
            right, j = mapping[m.end() - 1]
            if right[0] - left[1] > 4:
                continue
            a, how = anchor(left, i, i + 1, doc.get("timing"))
            b, how2 = anchor(right, j, j + 1, doc.get("timing"))
            hits.append((round((a + b) / 2, 3), how if how == how2 else "段内估算"))
        if hits:
            return hits
    raise ValueError("未匹配，请选用转写原文中的连续短语，或用 --around 指定秒数")


def gap_scan(path, targets, base=None):
    """Rank low-resolution changes locally. At most six full OCR reads."""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(path))
    groups = []
    try:
        for a, b in targets:
            samples = []
            for t in np.linspace(a + 0.35, b - 0.35, min(24, max(4, int((b - a) / 2)))):
                if not cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000):
                    continue
                ok, im = cap.read()
                if not ok:
                    continue
                small = cv2.resize(im, (192, 108), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                if gray.std() < 5:
                    continue
                edges = cv2.Canny(gray, 60, 150)
                density = float(edges.mean())
                samples.append((round(float(t), 3), density, gray))
            keep = []
            # Prefer detailed screens, then visually distinct moments.
            # Choose across time, not six neighboring frames of the busiest screen.
            bins = {}
            for sample in sorted(samples, key=lambda r: -r[1]):
                bins.setdefault(int((sample[0] - a) * 6 / (b - a)), sample)
            ordered = sorted(bins.values(), key=lambda r: -r[1])
            for t, score, gray in ordered:
                if all(
                    abs(t - k) > 1.5 and cv2.absdiff(gray, g).mean() > 4
                    for k, _, g in keep
                ):
                    keep.append((t, score, gray))
                if len(keep) >= 6:
                    break
            groups.append(keep)
    finally:
        cap.release()
    times = [group[j][0] for j in range(6) for group in groups if j < len(group)][:6]
    if not times:
        return [], [round((a + b) / 2, 2) for a, b in targets[:3]]
    rows, _ = scan(path, sorted(times), "full", base=base)
    return rows, times[:3]


def shortlist(path, center, duration, mode, dense=False):
    """Decode one neighborhood. Keep actual frame times and reject fades and duplicates."""
    import cv2
    import numpy as np

    if center < 0 or (duration and center >= duration):
        raise ValueError("定位点超出视频时长")
    cap = cv2.VideoCapture(str(path))
    candidates = []
    try:
        last = max(0, duration - 0.06) if duration else center + 2
        times = sorted({min(last, max(0, center + i)) for i in (-2, -1, 0, 1, 2)})

        def schedule():
            yield from times
            if dense or not candidates or max(x[4] for x in candidates) < 0.2:
                # Second pass only for a failed coarse search or explicit fine review.
                extra = {min(last, max(0, center + i / 4)) for i in range(-7, 8)}
                yield from sorted(extra - set(times))

        for t in schedule():
            image = None
            if cap.isOpened() and cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000):
                ok, image = cap.read()
                pts = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
                if not ok or not np.isfinite(pts) or abs(pts - t) > 0.25:
                    image = None
            if image is None:
                image = frame(path, t)
                pts = t
            if image is None:
                continue
            if image.shape[1] > 1280:
                image = cv2.resize(
                    image,
                    (1280, round(image.shape[0] * 1280 / image.shape[1])),
                    interpolation=cv2.INTER_AREA,
                )
            region = image[int(image.shape[0] * 0.65) :] if mode == "text" else image
            gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
            sig = cv2.resize(gray, (192, 108), interpolation=cv2.INTER_AREA)
            sharp = cv2.Laplacian(gray, cv2.CV_32F).var()
            quality = (
                min(1, np.log1p(sharp) / 6) * 0.55 + min(1, gray.std() / 40) * 0.45
            )
            if gray.std() < 6 or gray.mean() < 6 or gray.mean() > 250:
                quality *= 0.05
            value = quality - 0.09 * abs(pts - center)
            candidates.append((value, round(pts, 3), image, sig, quality))
    finally:
        cap.release()
    if not candidates:
        raise RuntimeError("附近没有可读取的帧")
    candidates.sort(key=lambda x: x[1])
    best = max(item[4] for item in candidates)
    if mode == "motion":
        # A hard cut often changes a large fraction of the colour histogram.
        # Keep the contiguous shot surrounding the nearest usable sample.
        def histogram(row):
            small = cv2.resize(row[2], (180, 120), interpolation=cv2.INTER_AREA)
            h = cv2.calcHist(
                [cv2.cvtColor(small, cv2.COLOR_BGR2HSV)],
                [0, 1, 2],
                None,
                [16, 4, 8],
                [0, 180, 0, 256, 0, 256],
            )
            return cv2.normalize(h, None, 1, 0, cv2.NORM_L1)

        ref = max(range(len(candidates)), key=lambda i: candidates[i][0])
        hists = list(map(histogram, candidates))
        first = last = ref
        while (
            first > 0
            and cv2.compareHist(
                hists[first], hists[first - 1], cv2.HISTCMP_BHATTACHARYYA
            )
            < 0.5
        ):
            first -= 1
        while (
            last + 1 < len(candidates)
            and cv2.compareHist(hists[last], hists[last + 1], cv2.HISTCMP_BHATTACHARYYA)
            < 0.5
        ):
            last += 1
        candidates = candidates[first : last + 1]
    kept = []
    for row in sorted(candidates, key=lambda r: r[0], reverse=True):
        if row[4] < best * 0.52:
            continue

        def similar(other, row=row):
            diff = cv2.absdiff(row[3], other[3])
            # A small changed subtitle on a static background must survive.
            return diff.mean() < 2.8 and np.mean(diff > 32) < 0.002

        if not any(similar(k) for k in kept):
            kept.append(row)
    if not kept:
        kept = [max(candidates, key=lambda x: x[0])]
    if mode == "motion":
        ordered = sorted(kept, key=lambda item: item[1])
        if len(ordered) > 3:
            ordered = [
                ordered[0],
                min(ordered[1:-1], key=lambda x: abs(x[1] - center)),
                ordered[-1],
            ]
        return ordered
    if mode == "layout":
        return kept[:1]
    return kept[:5]


def review(
    path,
    times,
    mode,
    base,
    refresh=False,
    *,
    search=False,
    duration=0,
    phrase="",
    dense=False,
):
    import cv2

    from storage import atomic, fresh, load, save

    engine = None
    files = []
    rows = []
    source_time = path.stat().st_mtime_ns

    def one(t, image=None):
        nonlocal engine
        direct = mode in ("layout", "motion")
        name = f".{'direct' if direct else mode}-{round(1000 * t)}"
        jpg = base.with_suffix(name + ".jpg")
        metadata = base.with_suffix(name + ".ocr")
        result = None if refresh else load(metadata)
        if (
            not result
            or not fresh(jpg)
            or source_time > jpg.stat().st_mtime_ns
            or "confidence" not in result
        ):
            if image is None:
                image = frame(path, t)
            if image is None:
                return None
            if direct:
                result = {"text": "", "confidence": 1.0, "reason": "直接看图"}
            else:
                if engine is None:
                    from rapidocr_onnxruntime import RapidOCR

                    engine = RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1)
                crop = image[int(image.shape[0] * 0.65) :] if mode == "text" else image
                try:
                    found, _ = engine(crop, use_cls=False)
                except (RuntimeError, ValueError, cv2.error):
                    found = []
                lines = [
                    (s.strip(), float(score))
                    for box, s, score in found or []
                    if s.strip()
                ]
                text = " ".join(s for s, c in lines if c >= 0.65)
                reason = ""
                if len(text) < 4:
                    reason = "文字不足"
                elif any(c < 0.85 for _, c in lines):
                    reason = "含低置信文字"
                elif len(text) > 520:
                    reason = "画面文字密集"
                result = {
                    "text": text[:520],
                    "reason": reason,
                    "confidence": sum(c for _, c in lines) / max(1, len(lines)),
                }
            atomic(
                jpg,
                cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 93])[
                    1
                ].tobytes(),
            )
            save(metadata, result)
        return result, jpg

    def normalize(s):
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s).casefold())

    seen = set()
    for center in dict.fromkeys(times):
        samples = (
            shortlist(path, center, duration, mode, dense)
            if search
            else [(1, center, None, None, 1)]
        )
        choices = []
        for score, t, image, _, _ in samples:
            item = one(t, image)
            if not item:
                continue
            result, jpg = item
            text = result["text"]
            relevance = 0
            if phrase and text:
                a, b = normalize(phrase), normalize(text)
                if a and a in b:
                    relevance = 1
                else:
                    relevance = difflib.SequenceMatcher(
                        None, a, b
                    ).find_longest_match().size / max(1, len(a))
            rank = (
                score * 0.4
                + result["confidence"] * 0.45
                + min(1, len(text) / 6) * 0.15
                + relevance * 0.65
            )
            if phrase and text and relevance < 0.5 and not result["reason"]:
                result = dict(result, reason="文字与定位短语关联弱")
            choices.append((rank, t, result, jpg))
        if not choices:
            raise RuntimeError(f"无法提取 {center:g} 秒的画面")
        if mode != "motion":
            choices = sorted(choices, key=lambda c: c[0], reverse=True)[
                : 2 if search and mode == "text" else 1
            ]
        for _, t, result, jpg in sorted(choices, key=lambda c: c[1]):
            if t in seen:
                continue
            seen.add(t)
            msg = f"{t:g}s " + result["text"]
            if result["reason"]:
                msg += f" 〔需看原帧，{result['reason']}〕"
                files.append(str(jpg.resolve()))
            rows.append([t, t + 0.001, msg])
    return rows, files
