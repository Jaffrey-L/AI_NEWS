"""Reject article links whose publisher explicitly requires payment to read."""

from __future__ import annotations

import gzip
import io
import re
import sys
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
from threading import Lock
from urllib.parse import urlparse


_PAID_TEXT = re.compile(
    r"\b(?:this (?:post|article|story) is (?:only )?for paid subscribers|"
    r"become a paid subscriber to (?:continue|read)|paid subscribers only|"
    r"continue reading with a paid subscription|upgrade to paid to read the rest)\b",
    re.IGNORECASE,
)
_PAID_ZH_TEXT = re.compile(
    r"(?:此(?:篇|文章|内容)?(?:内容)?为付费阅读[，,。\s]*请付费后查看|"
    r"(?:开通|购买|升级)(?:付费)?(?:VIP|会员|订阅)[^。！？\n]{0,16}(?:阅读|查看|解锁)(?:全文|完整内容|剩余内容)|"
    r"(?:付费|VIP专享|VIP专属|会员专享|会员专属)[^。！？\n]{0,10}(?:阅读|查看|解锁)(?:全文|完整内容|剩余内容)|"
    r"(?:阅读全文|查看全文|阅读完整内容)[^。！？\n]{0,12}(?:需|须|请)(?:先)?(?:付费|开通付费会员|购买会员)|"
    r"成为会员即可阅读全文|(?<!免费)订阅后阅读全文|付费后可查看|"
    r"本文为(?:会员专享|付费)内容)"
)
_PAID_SCHEMA = re.compile(r'"isAccessibleForFree"\s*:\s*false\b', re.IGNORECASE)
_MEDIUM_PAYWALL = re.compile(
    r"the author made this story available to medium members only", re.IGNORECASE,
)
_UNKNOWN_ACCESS_URLS: set[str] = set()
_UNKNOWN_LOCK = Lock()
_MAX_PAGE_BYTES = 1_500_000


class _PageText(HTMLParser):
    """Keep word boundaries while removing markup from visible page text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "p", "div", "section", "article", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "div", "section", "article", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")


def _plain_page_text(html: str) -> str:
    parser = _PageText()
    parser.feed(html)
    text = " ".join(parser.parts)
    text = re.sub(r"[ \t\f\v]+", " ", unescape(text))
    text = re.sub(r"(?<=[\u4e00-\u9fff]) +(?=[\u4e00-\u9fff])", "", text)
    return re.sub(r"\bVIP\s+(?=专享|专属)", "VIP", text, flags=re.IGNORECASE)


def page_requires_payment(html: str, url: str = "") -> bool:
    """Look for an explicit article paywall, not generic subscription marketing."""
    plain = _plain_page_text(html)
    host = urlparse(url).hostname or ""
    medium_article = host == "medium.com" or host.endswith(".medium.com")
    return bool(_PAID_SCHEMA.search(html) or _PAID_TEXT.search(plain)
                or _PAID_ZH_TEXT.search(plain)
                or (medium_article and _MEDIUM_PAYWALL.search(plain)))


def _read_page_html(response) -> str:
    """Decode HTTP content encoding before inspecting article text."""
    body = response.read(_MAX_PAGE_BYTES + 1)
    if len(body) > _MAX_PAGE_BYTES:
        raise ValueError("Page response exceeds inspection limit")
    headers = getattr(response, "headers", None)
    encoding_header = headers.get("Content-Encoding", "") if headers else ""
    for encoding in reversed([part.strip().lower() for part in encoding_header.split(",")]):
        if encoding in {"", "identity"}:
            continue
        if encoding in {"gzip", "x-gzip"}:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                body = stream.read(_MAX_PAGE_BYTES + 1)
        elif encoding == "deflate":
            decoder = zlib.decompressobj()
            body = decoder.decompress(body, _MAX_PAGE_BYTES + 1)
            if not decoder.eof or decoder.unused_data:
                raise ValueError("Incomplete or invalid deflate response")
        else:
            raise ValueError(f"Unsupported content encoding: {encoding}")
        if len(body) > _MAX_PAGE_BYTES:
            raise ValueError("Decoded page exceeds inspection limit")
    return body.decode("utf-8", "replace")


@lru_cache(maxsize=512)
def source_requires_payment(url: str) -> bool:
    """Treat fetch failures as unknown; an HTTP 403 can be a bot block."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            html = _read_page_html(response)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, EOFError, ValueError, zlib.error):
        with _UNKNOWN_LOCK:
            _UNKNOWN_ACCESS_URLS.add(url)
        return False
    return page_requires_payment(html, url)


def log_unknown_selected(sources: list[dict]) -> None:
    """Record only unverified originals that survive into a generated issue."""
    with _UNKNOWN_LOCK:
        unknown = set(_UNKNOWN_ACCESS_URLS)
    for source in sources:
        url = source.get("sourceUrl") or source.get("url")
        if url in unknown:
            print(f"Selected original has unverified access: {url}", file=sys.stderr)


def exclude_paid_sources(items: list[dict], checker=source_requires_payment) -> list[dict]:
    """Keep source order while checking article URLs in parallel."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        paid = list(pool.map(
            lambda item: page_requires_payment(
                "\n".join(str(item.get(field) or "") for field in ("bodyText", "summary", "excerpt")),
                item.get("sourceUrl") or item.get("url") or "",
            )
            or checker(item.get("sourceUrl") or item["url"]), items
        ))
    for item, requires_payment in zip(items, paid):
        if requires_payment:
            print(f"Excluded paid original: {item.get('sourceUrl') or item.get('url')}", file=sys.stderr)
    return [item for item, requires_payment in zip(items, paid) if not requires_payment]
