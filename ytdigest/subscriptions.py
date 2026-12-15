"""Read a Google Takeout `subscriptions.csv`.

Takeout path: YouTube and YouTube Music/subscriptions/subscriptions.csv
Real header (English export): ``Channel Id,Channel Url,Channel Title``.
Exports in other UI languages translate the header, so columns are found by
name first and by content (a ``UC...`` channel id / a youtube URL) as fallback.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")


@dataclass(frozen=True)
class Channel:
    channel_id: str
    title: str
    url: str


def _norm(h: str) -> str:
    return re.sub(r"[^a-z]", "", h.lower())


def parse_subscriptions(text: str) -> list[Channel]:
    text = text.lstrip("﻿")
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return []

    header = [_norm(h) for h in rows[0]]
    id_col = url_col = title_col = None
    for i, h in enumerate(header):
        if h in ("channelid", "id"):
            id_col = i
        elif h in ("channelurl", "url"):
            url_col = i
        elif h in ("channeltitle", "title", "name"):
            title_col = i

    has_header = not any(CHANNEL_ID_RE.match(c.strip()) for c in rows[0])
    body = rows[1:] if has_header else rows

    # Fallback for translated headers: detect columns from the first data row.
    if id_col is None and body:
        sample = [c.strip() for c in body[0]]
        for i, c in enumerate(sample):
            if id_col is None and CHANNEL_ID_RE.match(c):
                id_col = i
            elif url_col is None and "youtube.com" in c:
                url_col = i
        if title_col is None:
            rest = [i for i in range(len(sample)) if i not in (id_col, url_col)]
            title_col = rest[0] if rest else None

    if id_col is None:
        raise ValueError("could not find a channel id column in subscriptions CSV")

    seen: set[str] = set()
    out: list[Channel] = []
    for row in body:
        cid = row[id_col].strip() if id_col < len(row) else ""
        if not CHANNEL_ID_RE.match(cid) or cid in seen:
            continue
        seen.add(cid)
        title = row[title_col].strip() if title_col is not None and title_col < len(row) else ""
        url = row[url_col].strip() if url_col is not None and url_col < len(row) else ""
        out.append(
            Channel(
                channel_id=cid,
                title=title or cid,
                url=url or f"https://www.youtube.com/channel/{cid}",
            )
        )
    return out


def load_subscriptions(path: Path) -> list[Channel]:
    return parse_subscriptions(Path(path).read_text(encoding="utf-8-sig"))


def load_skip_list(path: Path) -> set[str]:
    """One channel id or exact channel title per line; '#' starts a comment."""
    path = Path(path)
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(line.casefold())
    return out


def apply_skip_list(channels: list[Channel], skip: set[str]) -> list[Channel]:
    return [c for c in channels if c.channel_id.casefold() not in skip and c.title.casefold() not in skip]


_URL_ID_RE = re.compile(r"youtube\.com/channel/(UC[0-9A-Za-z_-]{22})")


def load_channel_list(path: Path, subscriptions: list[Channel]) -> tuple[list[Channel], list[str]]:
    """Read an allow-list (data/channels.txt). Each line is one of:
      UCxxxxxxxxxxxxxxxxxxxxxx  Optional name   (any channel, subscribed or not)
      https://www.youtube.com/channel/UCxxxx...
      Exact channel title from subscriptions.csv (case-insensitive)
    '#' starts a comment. Returns (channels, lines that matched nothing)."""
    by_title = {c.title.casefold(): c for c in subscriptions}
    by_id = {c.channel_id: c for c in subscriptions}
    out: dict[str, Channel] = {}
    unmatched: list[str] = []
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        first, _, rest = line.partition(" ")
        m = _URL_ID_RE.search(first)
        cid = m.group(1) if m else (first if CHANNEL_ID_RE.match(first) else None)
        if cid:
            known = by_id.get(cid)
            title = rest.strip() or (known.title if known else cid)
            out[cid] = Channel(cid, title, f"https://www.youtube.com/channel/{cid}")
        elif line.casefold() in by_title:
            c = by_title[line.casefold()]
            out[c.channel_id] = c
        else:
            unmatched.append(line)
    return list(out.values()), unmatched


_PAGE_ID_RES = (
    re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[0-9A-Za-z_-]{22})"'),
    re.compile(r'"externalId":"(UC[0-9A-Za-z_-]{22})"'),
    re.compile(r'"channelId":"(UC[0-9A-Za-z_-]{22})"'),
)
_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')


def channel_id_from_page(html: str) -> tuple[str | None, str | None]:
    for rx in _PAGE_ID_RES:
        m = rx.search(html)
        if m:
            t = _TITLE_RE.search(html)
            return m.group(1), (t.group(1) if t else None)
    return None, None


def resolve_channel(ref: str, get=None) -> tuple[str, str]:
    """Turn '@handle', a channel/handle/video URL or a UC id into (channel_id, title)."""
    import html as _html

    import requests

    ref = ref.strip()
    if CHANNEL_ID_RE.match(ref):
        return ref, ref
    m = _URL_ID_RE.search(ref)
    if m:
        return m.group(1), m.group(1)
    url = ref if ref.startswith("http") else f"https://www.youtube.com/{ref if ref.startswith('@') else '@' + ref}"
    get = get or (lambda u: requests.get(u, timeout=30, headers={"Accept-Language": "en"}).text)
    cid, title = channel_id_from_page(get(url))
    if not cid:
        raise ValueError(f"could not find a channel id on {url}")
    return cid, _html.unescape(title) if title else cid
