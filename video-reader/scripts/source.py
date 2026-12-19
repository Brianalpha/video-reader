"""Public single-item sources. Fresh ephemeral contexts, no personal profile."""

import html
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def canonical(raw):
    raw = raw.replace(r"\://", "://").replace(r"\&", "&")
    if "://" not in raw and Path(raw).is_file():
        return str(Path(raw).resolve())
    links = re.findall(r'https?://[^\s<>"，。！、）】]+', raw)
    if len(set(links)) > 1:
        raise ValueError("检测到多个链接，请每次传入一个作品，分条处理")
    if not links:
        raise ValueError("需要视频网页链接或本地文件")
    url = links[0].rstrip("),.;'”]")
    p = urlsplit(url)
    if p.hostname == "v.douyin.com":
        short = re.match(r"/([A-Za-z0-9_-]+)/?", p.path)
        if short:
            return "https://v.douyin.com/" + short[1] + "/"
    if p.hostname and (
        p.hostname == "douyin.com" or p.hostname.endswith(".douyin.com")
    ):
        ids = set(parse_qs(p.query).get("modal_id", []))
        if len(ids) > 1:
            raise ValueError("链接中有多个不同的作品编号")
        mid = next(iter(ids), "")
        found = re.search(r"/(?:share/)?video/([0-9]{12,24})", p.path)
        if found:
            if mid and mid != found[1]:
                raise ValueError("路径与 modal_id 的作品编号冲突，请指定目标作品")
            mid = found[1]
        if re.fullmatch(r"\d{12,24}", mid):
            return "https://www.douyin.com/video/" + mid
    return url


def addresses(obj):
    urls = obj.get("url_list") or []
    if isinstance(urls, dict):
        urls = [urls.get(k) for k in ("main_url", "backup_url", "fallback_url")]
    return [
        u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))
    ]


def get_bytes(urls, headers, dest=None):
    import requests

    for u in dict.fromkeys(urls):
        try:
            with requests.get(u, headers=headers, timeout=(5, 20), stream=True) as r:
                r.raise_for_status()
                limit = 1024**3 if dest else 8 * 1024**2
                if int(r.headers.get("Content-Length") or 0) > limit:
                    continue
                if "text/html" in r.headers.get("Content-Type", ""):
                    continue
                if dest:
                    with dest.open("wb") as f:
                        for block in r.iter_content(131072):
                            f.write(block)
                            if f.tell() > limit:
                                raise ValueError("单文件超过 1GB")
                    if dest.stat().st_size > 128:
                        return dest
                else:
                    return r.raw.read(limit, decode_content=True).decode("utf-8-sig")
        except (requests.RequestException, UnicodeError, OSError):
            continue
    raise RuntimeError("媒体或字幕地址不可用")


def decode(text, ext=""):
    text = text.lstrip("\ufeff \r\n")
    rows = []
    if text.startswith("{") or (
        text.startswith("[") and not text.lower().startswith("[script info]")
    ):
        doc = json.loads(text)
        if isinstance(doc, list):
            doc = {"body": doc}
        for item in doc.get("events", []):
            if "segs" in item:
                start = item.get("tStartMs", 0) / 1000
                rows.append(
                    [
                        start,
                        start + item.get("dDurationMs", 2000) / 1000,
                        "".join(i.get("utf8", "") for i in item["segs"]),
                    ]
                )
        for item in doc.get("utterances", []):
            rows.append(
                [item["start_time"] / 1000, item["end_time"] / 1000, item["text"]]
            )
        for item in doc.get("body", []):
            rows.append([float(item["from"]), float(item["to"]), item["content"]])
    else:
        import pysubs2

        try:
            subs = pysubs2.SSAFile.from_string(
                text,
                format_=ext if ext in ("srt", "vtt", "ass", "ssa", "ttml") else None,
                keep_html_tags=True,
            )
        except pysubs2.exceptions.Pysubs2Error as exc:
            raise ValueError("无法解析字幕") from exc
        rows = [
            [s.start / 1000, s.end / 1000, s.plaintext]
            for s in subs
            if not s.is_comment
        ]
    out = []
    for a, b, s in rows:
        s = html.unescape(
            re.sub(
                r"</?(?:[bius]|font|ruby|rt|c|v|lang)(?:[ .][^>]*)?>|<\d{2}:[\d:.]+>",
                "",
                s,
                flags=re.IGNORECASE,
            )
        )
        parts = s.strip().splitlines()
        if out and parts and parts[0].strip() == out[-1][2] and a <= out[-1][1] + 0.2:
            parts.pop(0)
            if not parts:
                out[-1][1] = max(out[-1][1], round(b, 2))
        s = " ".join(" ".join(parts).split())
        if s and math.isfinite(b) and b > a >= 0:
            out.append([round(a, 2), round(b, 2), s])
    return sorted(out, key=lambda r: r[0])


def usable_subs(rows, duration):
    """Reject obvious excerpts, title cards and sparse sound-effect tracks."""
    if not rows:
        return False
    if not duration:
        duration = max(r[1] for r in rows)
    if not math.isfinite(duration) or duration <= 0:
        return False
    covered = end = biggest_gap = chars = 0
    for a, b, text in rows:
        if not (0 <= a < b <= duration + max(2, 0.03 * duration)):
            return False
        if re.fullmatch(
            r"[\s♪♫\[（(【]*(?:music|applause|音乐|掌声|音效|背景音乐|BGM)?[\s♪♫\]）)】]*",
            text,
            re.IGNORECASE,
        ):
            continue
        biggest_gap = max(biggest_gap, a - end)
        covered += max(0, min(b, duration) - max(a, end))
        end = max(end, b)
        chars += sum(c.isalnum() for c in text)
    gap_limit = min(45, max(5, duration * 0.18))
    return (
        chars >= max(1, duration * 0.4)
        and covered >= duration * 0.25
        and max(biggest_gap, duration - end) <= gap_limit
    )


def lang_code(tag):
    code = tag.lower().split("-")[0].split("_")[0]
    return {"cmn": "zh", "zho": "zh", "chi": "zh", "yue": "zh", "eng": "en"}.get(
        code, code
    )


def select_subs(groups, headers, duration, language="auto", info=None):
    # Unknown runtime cannot establish that an online caption covers the work.
    if not duration:
        return []
    if language == "original" and not (info or {}).get("original_language"):
        # Automatic translations cannot reliably identify the spoken language.
        return []
    candidates = []
    for index, group in enumerate(groups):
        for lang in group or {}:
            code = lang_code(lang)
            if lang == "live_chat" or (
                language not in ("auto", "original") and language != code
            ):
                continue
            if (
                language == "original"
                and info
                and info.get("original_language")
                and code != lang_code(info["original_language"])
            ):
                continue
            priority = 0 if language == "original" else {"zh": 0, "en": 1}.get(code, 2)
            candidates.append((priority, index, lang))
    for _, index, lang in sorted(candidates)[:6]:
        group = groups[index]
        for sub in sorted(
            group[lang],
            key=lambda x: {"json3": 0, "srt": 1, "vtt": 2, "json": 3}.get(
                x.get("ext"), 9
            ),
        )[:3]:
            try:
                rows = decode(
                    sub.get("data") or get_bytes([sub["url"]], headers),
                    sub.get("ext"),
                )
                if usable_subs(rows, duration):
                    if info is not None:
                        kind = "自动字幕" if index else "平台字幕"
                        if "tlang=" in (sub.get("url") or ""):
                            kind = "自动翻译字幕"
                        info["caption"] = f"{kind} · {lang}"
                    return rows
            except (
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                AttributeError,
                IndexError,
                OSError,
            ):
                continue
    return []


def douyin(url, visual=False, language="auto"):
    from playwright.sync_api import Error as BrowserError
    from playwright.sync_api import sync_playwright

    mid = url.split("/")[-1]
    data = None
    with sync_playwright() as p:
        for channel in ("msedge", "chrome", None):
            try:
                b = p.chromium.launch(
                    channel=channel, headless=True, args=["--mute-audio"]
                )
                break
            except BrowserError:
                if channel is None:
                    raise RuntimeError("缺少可用的 Edge、Chrome 或 Playwright Chromium")
        try:
            page = b.new_page(locale="zh-CN")
            page.route(
                "**/*",
                lambda r: (
                    r.abort()
                    if r.request.resource_type in ("image", "media", "font")
                    or "douyinvod.com/" in r.request.url
                    else r.continue_()
                ),
            )

            def collect(r):
                nonlocal data
                if data or "/aweme/detail/" not in r.url or mid not in r.url:
                    return
                try:
                    obj = r.json().get("aweme_detail") or {}
                    if str(obj.get("aweme_id")) == mid and obj.get("video"):
                        data = obj
                except (BrowserError, ValueError, TypeError, AttributeError):
                    return

            page.on("response", collect)
            deadline = time.monotonic() + 24
            for attempt in range(2):
                try:
                    page.goto(url, wait_until="commit", timeout=9000)
                    end = min(deadline, time.monotonic() + 9)
                    while not data and time.monotonic() < end:
                        page.wait_for_timeout(100)
                    if data or time.monotonic() >= deadline or "验证" in page.title():
                        break
                except BrowserError:
                    if attempt or page.is_closed():
                        raise
            if not data:
                raise RuntimeError("未能获得指定作品的公开详情")
            headers = {
                "User-Agent": page.evaluate("navigator.userAgent"),
                "Referer": url,
            }
        finally:
            b.close()
    d = data
    v = d["video"]
    seconds = (v.get("duration") or d.get("duration") or 0) / 1000
    chapters = [
        [round(i.get("timestamp", 0) / 1000, 1), i.get("desc", "")]
        for i in d.get("chapter_list") or []
    ]
    title = (d.get("desc") or "").split("#")[0][:180]
    info = {
        "title": title,
        "author": (d.get("author") or {}).get("nickname", ""),
        "seconds": seconds,
        "chapters": chapters,
    }
    rows = []
    if not visual and language != "asr":
        group = {}
        automatic = {}
        for x in d.get("interaction_stickers") or []:
            for i in (x.get("auto_video_caption_info") or {}).get(
                "auto_captions"
            ) or []:
                for u in addresses(i.get("url") or {}):
                    automatic.setdefault(i.get("language") or "zh", []).append(
                        {"url": u, "ext": "json"}
                    )
        for i in ((v.get("cla_info") or {}).get("caption_infos") or []) + (
            v.get("subtitleInfos") or []
        ):
            u = i.get("url") or i.get("Url")
            if isinstance(u, str):
                group.setdefault(
                    i.get("lang") or i.get("LanguageCodeName") or "zh", []
                ).append({"url": u})
        rows = select_subs([group, automatic], headers, seconds, language, info)
    sounds = [i.get("audio_meta") or {} for i in v.get("bit_rate_audio") or []]
    audio = [
        u
        for i in sorted(sounds, key=lambda i: i.get("size") or 1e12)
        for u in addresses(i)
    ]
    choices = [i.get("play_addr") or {} for i in v.get("bit_rate") or []]
    choices.sort(
        key=lambda i: (
            min(i.get("height") or 0, i.get("width") or 0) < 500,
            i.get("data_size") or 1e12,
        )
    )
    video = [u for i in choices[:3] + [v.get("play_addr") or {}] for u in addresses(i)]
    return info, rows, headers, audio, video


def resolve(url):
    if urlsplit(url).hostname == "v.douyin.com":
        import requests

        try:
            with requests.get(url, stream=True, timeout=(4, 6)) as r:
                resolved = canonical(r.url)
                if re.fullmatch("https://www[.]douyin[.]com/video/[0-9]+", resolved):
                    return resolved
        except (requests.RequestException, ValueError):
            return url
    return url


def generic(url, tmp, visual=False, language="auto", captions_only=False):
    import yt_dlp

    class Quiet:
        def debug(self, *args, **kw):
            pass

        info = warning = error = debug

    opts = {
        "logger": Quiet(),
        "quiet": True,
        "noplaylist": True,
        "playlistend": 1,
        "socket_timeout": 10,
        "retries": 1,
        "cachedir": False,
        "extractor_retries": 1,
        "skip_download": True,
        "listsubtitles": not visual,
        "writesubtitles": not visual,
        "writeautomaticsub": not visual,
    }
    with yt_dlp.YoutubeDL(opts) as y:
        raw = y.extract_info(url, download=False, process=False)
        for _ in range(3):
            if raw.get("_type") not in ("url", "url_transparent"):
                break
            raw = y.extract_info(raw["url"], download=False, process=False)
    if raw.get("is_live") or raw.get("_type") in ("playlist", "multi_video"):
        raise ValueError("请给单条点播链接")
    dur = raw.get("duration") or 0
    info = {
        "seconds": dur,
        "title": (raw.get("title") or "")[:180],
        "author": raw.get("uploader") or "",
        "chapters": [
            [i["start_time"], i.get("title", "")] for i in raw.get("chapters") or []
        ],
    }
    info["original_language"] = raw.get("language") or ""
    rows = (
        []
        if visual or language == "asr"
        else select_subs(
            [raw.get("subtitles"), raw.get("automatic_captions")],
            raw.get("http_headers", {}),
            dur,
            language,
            info,
        )
    )
    if rows or captions_only:
        return info, rows, None
    opts.update(
        skip_download=False,
        listsubtitles=False,
        writesubtitles=False,
        writeautomaticsub=False,
        outtmpl=str(tmp / "media.%(ext)s"),
        max_filesize=1024**3,
        format="bestvideo[height<=720]/best/bestvideo"
        if visual
        else "bestaudio[abr<=128]/bestaudio/worst[acodec!=none]/best",
    )
    with yt_dlp.YoutubeDL(opts) as y:
        y.process_ie_result(raw, download=True)
    media = next(
        (i for i in tmp.glob("media.*") if i.suffix not in (".part", ".ytdl")), None
    )
    if not media:
        raise RuntimeError("没有可用媒体")
    if not visual and raw.get("vcodec") == "none":
        info["audio_only"] = True
    return info, [], media
