"""Video-clock queries and intervals without transcript evidence."""


def window_rows(doc, start, end):
    result = []
    timing = doc.get("timing", {})
    for a, b, text in doc["rows"]:
        if b <= start or a >= end:
            continue
        tokens = timing.get(str(a))
        if not tokens:
            result.append([a, b, text])
            continue
        inside = [
            i
            for i, (l, r, t) in enumerate(tokens)
            if start <= t < end and any(c.isalnum() for c in text[l:r])
        ]
        if inside:
            i, j = inside[0], inside[-1]
            first = tokens[i][0] if i else 0
            last = tokens[j + 1][0] if j + 1 < len(tokens) else len(text)
            result.append([tokens[i][2], min(b, end), text[first:last].strip()])
    return result


def gaps(doc, threshold=8.0):
    """A lack of timed text is a cue to inspect, not a measurement of silence."""
    end = doc["info"]["seconds"]
    if not end or doc.get("sampled") or doc["method"] == "抽样 OCR":
        return []
    cursor = 0.0
    found = []
    for a, b, text in doc["rows"]:
        tokens = doc.get("timing", {}).get(str(a))
        spans = (
            (
                (t, min(b, t + 0.45))
                for l, r, t in tokens
                if any(c.isalnum() for c in text[l:r])
            )
            if tokens
            else [(a, b)]
        )
        for x, y in spans:
            if x - cursor >= threshold:
                found.append([round(cursor, 2), round(x, 2)])
            cursor = max(cursor, y)
    if end - cursor >= threshold:
        found.append([round(cursor, 2), round(end, 2)])
    return found


def intervals(duration, window, preview, chunk=900):
    if window:
        start, end = window
        if duration:
            end = min(end, duration)
        if start >= end:
            raise ValueError("起点超过媒体时长")
    elif preview and duration > 600:
        return [
            (i * (duration - 14) / 11, i * (duration - 14) / 11 + 14) for i in range(12)
        ]
    elif not duration:
        return [None]
    else:
        start, end = 0, duration
    if end - start > 86400 * 365 or start + chunk <= start:
        raise ValueError("时间范围不合理")
    parts = []
    while end - start > chunk + 1:
        parts.append((start, start + chunk))
        start += chunk
    parts.append((start, end))
    return parts
