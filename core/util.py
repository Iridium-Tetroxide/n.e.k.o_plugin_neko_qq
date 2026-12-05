"""Small shared helpers: probability rolls, text shaping, Qzone JSONP parsing."""
from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime
from html import unescape
from typing import Any, Iterable, List, Optional

TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"[ \t\u00a0]+")
EMOJI_TAG_RE = re.compile(r"\[em\]e?\d+\[/em\]", re.IGNORECASE)
AT_TAG_RE = re.compile(r"@\{uin:(\d+),nick:([^,}]*)[^}]*\}")


def roll(percent: Any) -> bool:
    """Return True with ``percent`` probability.  0 never, 100 always."""
    try:
        p = float(percent)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    if p >= 100:
        return True
    return random.random() * 100.0 < p


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def truncate_chars(text: str, limit: Any) -> str:
    """Apply the user's read-length convention: 0 = everything, -1 = nothing."""
    text = text or ""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 0
    if n < 0:
        return ""
    if n == 0:
        return text
    return text[:n]


def html_to_text(raw: str) -> str:
    text = TAG_RE.sub(" ", raw or "")
    text = unescape(text)
    text = SPACE_RE.sub(" ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def clean_zone_text(text: Any) -> str:
    value = str(text or "")
    value = EMOJI_TAG_RE.sub("", value)
    value = AT_TAG_RE.sub(lambda m: "@" + (m.group(2) or m.group(1)), value)
    value = re.sub(r"\[em\][^\[]*\[/em\]", "", value, flags=re.IGNORECASE)
    value = value.replace("\u200b", "")
    value = SPACE_RE.sub(" ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def split_bubbles(text: str, max_bubbles: int = 3, max_chars: int = 400) -> List[str]:
    """Split one model answer into chat-sized bubbles without losing content."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        max_bubbles = max(1, int(max_bubbles))
    except (TypeError, ValueError):
        max_bubbles = 3
    try:
        max_chars = max(40, int(max_chars))
    except (TypeError, ValueError):
        max_chars = 400

    raw_parts = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    parts: List[str] = []
    for part in raw_parts:
        while len(part) > max_chars:
            cut = part.rfind("。", 0, max_chars)
            if cut < 40:
                cut = max_chars
            else:
                cut += 1
            parts.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            parts.append(part)
    if len(parts) > max_bubbles:
        head = parts[: max_bubbles - 1]
        head.append("".join(parts[max_bubbles - 1 :]))
        parts = head
    return [p for p in parts if p]


def gtk(p_skey: str) -> str:
    """QQ web g_tk: DJB-style hash over p_skey, masked to 31 bits."""
    h = 5381
    for ch in str(p_skey or ""):
        h += (h << 5) + ord(ch)
    return str(h & 0x7FFFFFFF)


def unwrap_jsonp(text: str) -> Any:
    """Extract the JSON payload from any of the Qzone JSONP/HTML shims."""
    body = (text or "").strip()
    begin = -1
    for marker in ("frameElement.callback(", "callback(", "_preloadCallback("):
        at = body.rfind(marker)
        if at < 0:
            continue
        from_at = at + len(marker)
        match = re.search(r"[{\[]", body[from_at:])
        if match:
            begin = from_at + match.start()
            break
    if begin < 0:
        match = re.search(r"[{\[]", body)
        if not match:
            raise ValueError("响应中没有 JSON")
        begin = match.start()
    open_char = body[begin]
    close_char = "}" if open_char == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    end = -1
    for idx in range(begin, len(body)):
        ch = body[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == open_char:
            depth += 1
        elif ch == close_char:
            depth -= 1
            if depth == 0:
                end = idx
                break
    if end < 0:
        raise ValueError("响应中的 JSON 不完整")
    return json.loads(body[begin : end + 1])


def fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")


def now_ts() -> float:
    return time.time()


def in_quiet_hours(start: Any, end: Any, ts: Optional[float] = None) -> bool:
    try:
        a = int(start) % 24
        b = int(end) % 24
    except (TypeError, ValueError):
        return False
    if a == b:
        return False
    hour = datetime.fromtimestamp(ts if ts is not None else time.time()).hour
    if a < b:
        return a <= hour < b
    return hour >= a or hour < b


def dedupe(values: Iterable[Any]) -> List[str]:
    seen = set()
    out: List[str] = []
    for value in values:
        key = str(value).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def short_json(value: Any, limit: int = 1200) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def mask_secret(value: str, keep: int = 4) -> str:
    value = str(value or "")
    if len(value) <= keep:
        return "******" if value else ""
    return value[:keep] + "…" + value[-2:]


def message_preview(text: str, limit: int = 60) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def parse_qq_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = str(value).replace("，", ",").replace("、", ",").split(",")
    out: List[str] = []
    for item in items:
        text = str(item).strip()
        if text and text.isdigit() and text not in out:
            out.append(text)
    return out


def sender_label(name: str, qq: Any, fallback: str = "群友") -> str:
    name = (name or "").strip() or fallback
    return f"{name}({qq})" if qq else name


def strip_marker(text: str, marker: str) -> str:
    """Remove the silence marker from an answer and return what is left."""
    text = text or ""
    marker = marker or "[…]"
    if not marker:
        return text.strip()
    return text.replace(marker, " ").strip()


def looks_like_silence(text: str, marker: str) -> bool:
    remainder = strip_marker(text, marker)
    remainder = re.sub(r"[\s。，、！？.,!?~…—\-（）()\[\]【】\"'“”‘’]+", "", remainder)
    return not remainder


def first_line(text: str, limit: int = 80) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:limit]


FAVOR_TAG_RE = re.compile(r"<favor>\s*[+-]?\d+(?:\.\d+)?\s*</favor>", re.IGNORECASE)
# Tags in the wild are frequently mangled by the model: "< favor>", "<|favor>",
# "<վարor>1</favor>", "<особо>+1</favor>", or "< favor +1? > ...".  Match any
# XML-ish tag pair that carries a signed number so none of it reaches QQ.
_FAVOR_TAG_PAIR_RE = re.compile(
    r"[<＜][^<>＞\r\n]{0,40}[>＞]\s*[+-]?\d+(?:\.\d+)?\s*[<＜]\s*/\s*[^<>＞\r\n]{0,40}[>＞]"
)


def _is_favor_tag_line(line: str) -> bool:
    text = (line or "").strip()
    if not text or text[0] not in "<＜":
        return False
    if "favor" in text.lower():
        return True
    return bool(_FAVOR_TAG_PAIR_RE.search(text))


def strip_favor_tags(text: str) -> str:
    """Remove hidden favor tags, including the malformed ones models emit."""
    kept: List[str] = []
    for line in (text or "").splitlines():
        if _is_favor_tag_line(line):
            continue
        line = FAVOR_TAG_RE.sub("", line)
        line = _FAVOR_TAG_PAIR_RE.sub("", line)
        kept.append(line)
    return "\n".join(kept).strip()


_QUOTE_CUT_RE = re.compile(
    r"(^-{2,}\s*(?:原始邮件|Original Message)\s*-{2,}$)|(^在\s*.{0,120}\s*写道[:：]\s*$)|(^On\s.+wrote:\s*$)",
    re.IGNORECASE,
)


def strip_quoted_body(text: str) -> str:
    """Drop quoted history from an email body so the model answers only the new text."""
    kept: List[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if _QUOTE_CUT_RE.match(stripped):
            break
        if stripped.startswith(">"):
            continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    return cleaned or (text or "").strip()
