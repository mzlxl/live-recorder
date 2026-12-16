"""读取日报使用的公开订阅源和 Hacker News 搜索。"""

import gzip
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from http.client import HTTPException
from io import BytesIO
from time import monotonic
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zlib import error as CompressionError

FEEDS = (
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("GitHub Changelog", "https://github.blog/changelog/feed/"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/"),
    ("Product Hunt", "https://www.producthunt.com/feed"),
    ("Startups for the Rest of Us", "https://www.startupsfortherestofus.com/feed/podcast"),
)
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Entry:
    publisher: str
    url: str
    published: datetime
    title: str
    excerpt: str


def plain_text(value, limit):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value or "")).split())[:limit]


def web_url(value):
    value = (value or "").strip()
    if not value or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in ("https", "http") and parts.hostname and parts.username is None:
            return parts._replace(fragment="").geturl()
    except ValueError:
        pass
    return ""


def rss_entries(raw, publisher, begin, end):
    root = ElementTree.fromstring(raw)
    channel = root.find("channel")
    atom = root.tag == "{http://www.w3.org/2005/Atom}feed"
    if not atom and (root.tag != "rss" or channel is None):
        raise ValueError("无效的 RSS 或 Atom 订阅源")
    entries = []
    for row in root.findall("{*}entry") if atom else channel.findall("item"):
        date_text = row.findtext("{*}published") if atom else row.findtext("pubDate")
        if not date_text:
            continue
        try:
            stamp = datetime.fromisoformat(date_text) if atom else parsedate_to_datetime(date_text)
        except ValueError:
            continue
        if stamp.tzinfo is None or not begin <= stamp < end:
            continue
        link = (row.find("{*}link[@rel='alternate']") if atom else None)
        if atom and link is None:
            link = row.find("{*}link[@href]")
        url = web_url(link.get("href") if link is not None else row.findtext("{*}link"))
        title = plain_text(row.findtext("{*}title"), 180)
        excerpt = row.findtext("{*}summary") or row.findtext("{*}description") or row.findtext("{*}content")
        if url and title:
            entries.append(Entry(publisher, url, stamp, title, plain_text(excerpt, 480)))
    return entries[:8]


def hn_entries(raw, publisher, begin, end):
    hits = json.loads(raw)["hits"]
    if not isinstance(hits, list):
        raise TypeError("无效的 Hacker News 搜索结果")
    entries = []
    for row in hits:
        stamp = datetime.fromtimestamp(row["created_at_i"], tz=begin.tzinfo)
        title = plain_text(row.get("title"), 180)
        url = web_url(row.get("url"))
        if not url and row["objectID"].isdecimal():
            url = "https://news.ycombinator.com/item?id=" + row["objectID"]
        if begin <= stamp < end and url and title:
            entries.append(Entry(publisher, url, stamp, title, plain_text(row.get("story_text"), 480)))
    return entries


def load_source(publisher, url, parse, begin, end):
    request = Request(url, headers={"User-Agent": "LiveRecorderDailyDigest/1.0", "Accept-Encoding": "gzip"})
    for _ in range(2):
        try:
            raw = bytearray()
            with urlopen(request, timeout=10) as response:
                deadline = monotonic() + 18
                encoding = response.headers.get("Content-Encoding", "").lower()
                while chunk := response.read1(65536):
                    raw.extend(chunk)
                    if monotonic() >= deadline or len(raw) > MAX_RESPONSE_BYTES:
                        raise ValueError("订阅响应读取超限")
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=BytesIO(raw)) as compressed:
                    raw = compressed.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("订阅响应解压超限")
            return parse(raw, publisher, begin, end)
        except (OSError, EOFError, HTTPException, ValueError, TypeError, KeyError, AttributeError, OverflowError,
                CompressionError, ElementTree.ParseError) as error:
            logging.getLogger(__name__).warning("日报来源 %s 读取失败：%s", publisher, error)
    return None


def collect(begin):
    end = begin + timedelta(days=1)
    params = {"query": "AI", "hitsPerPage": 12,
              "numericFilters": f"created_at_i>={int(begin.timestamp())},created_at_i<{int(end.timestamp())}"}
    hn_url = "https://hn.algolia.com/api/v1/search?"
    sources = [
        ("Hacker News · Show HN", hn_url + urlencode({**params, "tags": "show_hn"}), hn_entries),
        ("Hacker News", hn_url + urlencode({**params, "tags": "story"}), hn_entries),
        *((name, url, rss_entries) for name, url in FEEDS),
    ]
    entries, failed = {}, []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = [pool.submit(load_source, name, url, parse, begin, end) for name, url, parse in sources]
        for (name, _, _), future in zip(sources, futures):
            result = future.result()
            if result is None:
                failed.append(name)
                continue
            for entry in result:
                entries.setdefault(entry.url.rstrip("/"), entry)
    return list(entries.values()), failed
