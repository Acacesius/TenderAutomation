#!/usr/bin/env python3
"""Crawl Nunavut Tenders listing/history pages and build a master tender index."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from config import settings

BASE_URL = settings.base_url
DB_PATH = str(settings.db_path)
EXPORT_DIR = settings.exports_dir

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 30
REQUEST_SLEEP_SECONDS = 0.35

STATUS_VALUES = {"open", "unawarded", "awarded", "unknown"}
ACTIVE_DB: "HistoryCrawlerDB | None" = None


@dataclass
class FetchResult:
    url: str
    status_code: int
    content_type: str
    html: str
    title: str
    error: str


@dataclass
class CrawlStats:
    pages_crawled: int = 0
    tender_rows_parsed: int = 0
    unique_references_seen: int = 0
    missing_detail_url: int = 0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def canonicalize_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    path = re.sub(r"/+", "/", parsed.path or "/")
    if not path:
        path = "/"
    # Keep query; remove fragment to prevent crawl loops.
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
        }
    )
    return session


def is_same_domain(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"nunavuttenders.ca", "www.nunavuttenders.ca"}


def is_probably_html_link(url: str) -> bool:
    lowered = url.lower().strip()
    if lowered.startswith("mailto:") or lowered.startswith("javascript:"):
        return False
    blocked_ext = (
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".zip",
        ".rar",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".svg",
        ".mp4",
    )
    return not lowered.endswith(blocked_ext)


def absolute_url(source_url: str, href: str) -> str:
    return canonicalize_url(urljoin(source_url, href))


def fetch_html(url: str, session: requests.Session) -> FetchResult:
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        final_url = canonicalize_url(resp.url)
        content_type = (resp.headers.get("Content-Type") or "").lower()

        if "html" not in content_type and "xml" not in content_type:
            return FetchResult(
                url=final_url,
                status_code=resp.status_code,
                content_type=content_type,
                html="",
                title="",
                error=f"Skipped non-HTML content-type: {content_type}",
            )

        html = resp.text or ""
        title = ""
        if html:
            soup = BeautifulSoup(html, "lxml")
            if soup.title:
                title = normalize_ws(soup.title.get_text(" ", strip=True))

        return FetchResult(
            url=final_url,
            status_code=resp.status_code,
            content_type=content_type,
            html=html,
            title=title,
            error="",
        )
    except requests.RequestException as exc:
        return FetchResult(
            url=url,
            status_code=0,
            content_type="",
            html="",
            title="",
            error=str(exc),
        )


def classify_status_from_text(text: str, fallback: str = "unknown") -> str:
    t = normalize_ws(text).lower()
    if "unaward" in t:
        return "unawarded"
    if "award" in t:
        return "awarded"
    if "open" in t or "currently" in t:
        return "open"
    if fallback in STATUS_VALUES:
        return fallback
    return "unknown"


def classify_page_type(html: str, url: str) -> str:
    soup = BeautifulSoup(html or "", "lxml")
    title_text = normalize_ws(soup.title.get_text(" ", strip=True) if soup.title else "")
    combined = f"{url} {title_text} {normalize_ws(soup.get_text(' ', strip=True)[:1800])}".lower()

    if "history" in combined or "archive" in combined or re.search(r"\b20\d{2}\b", combined):
        return "history"
    if "unaward" in combined:
        return "unawarded"
    if "award" in combined:
        return "awarded"
    if "open" in combined or "currently" in combined:
        return "open"
    if "nunavut tenders" in combined:
        return "home"
    return "listing"


def header_map(headers: list[str]) -> dict[str, int]:
    mapped: dict[str, int] = {}
    for idx, raw in enumerate(headers):
        h = raw.lower()
        if "ref" in h and "reference" not in mapped:
            mapped["reference"] = idx
        elif ("description" in h or "title" in h) and "description" not in mapped:
            mapped["description"] = idx
        elif ("location" in h or "fob" in h) and "location_fob" not in mapped:
            mapped["location_fob"] = idx
        elif ("issued" in h or "award date" in h or h == "date") and "issued_date" not in mapped:
            mapped["issued_date"] = idx
        elif "contact person" in h and "contact_person" not in mapped:
            mapped["contact_person"] = idx
        elif ("contact" in h or "email" in h or "phone" in h) and "contact_info" not in mapped:
            mapped["contact_info"] = idx
        elif ("closing" in h or "close" in h) and "closing_raw" not in mapped:
            mapped["closing_raw"] = idx
    return mapped


def parse_listing_tables(html: str, source_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    rows_out: list[dict] = []
    seen_refs: set[str] = set()

    current_bucket = classify_status_from_text(source_url, fallback="unknown")

    for element in soup.find_all(["h1", "h2", "h3", "h4", "b", "strong", "p", "font", "div", "table"]):
        if element.name != "table":
            section_text = normalize_ws(element.get_text(" ", strip=True)).lower()
            bucket_guess = classify_status_from_text(section_text, fallback="unknown")
            if bucket_guess != "unknown":
                current_bucket = bucket_guess
            continue

        trs = element.find_all("tr")
        if len(trs) < 2:
            continue

        first_cells = trs[0].find_all(["th", "td"])
        headers = [normalize_ws(c.get_text(" ", strip=True)) for c in first_cells]
        mapped = header_map(headers)

        if not mapped:
            mapped = {
                "reference": 0,
                "description": 1,
                "location_fob": 2,
                "issued_date": 3,
                "contact_person": 4,
                "contact_info": 5,
                "closing_raw": 6,
            }

        for tr in trs[1:]:
            tds = tr.find_all("td")
            if len(tds) < 2:
                continue

            def cell_text(key: str) -> str:
                idx = mapped.get(key)
                if idx is None or idx >= len(tds):
                    return ""
                return normalize_ws(tds[idx].get_text(" ", strip=True))

            ref_idx = mapped.get("reference", 0)
            if ref_idx >= len(tds):
                continue

            ref_cell = tds[ref_idx]
            ref_anchor = ref_cell.find("a", href=True)
            reference = normalize_ws(ref_cell.get_text(" ", strip=True))

            if ref_anchor:
                anchor_text = normalize_ws(ref_anchor.get_text(" ", strip=True))
                if anchor_text:
                    reference = anchor_text

            if not reference or len(reference) < 2:
                continue
            if reference in seen_refs:
                continue
            seen_refs.add(reference)

            detail_url = ""
            discovered_url = ""
            if ref_anchor and ref_anchor.get("href"):
                discovered_url = absolute_url(source_url, ref_anchor["href"])
                if is_probably_html_link(discovered_url):
                    detail_url = discovered_url

            bucket = classify_status_from_text(
                " ".join([current_bucket, source_url, cell_text("issued_date"), cell_text("closing_raw")]),
                fallback=current_bucket,
            )

            rows_out.append(
                {
                    "reference": reference,
                    "description": cell_text("description"),
                    "location_fob": cell_text("location_fob"),
                    "issued_date": cell_text("issued_date"),
                    "contact_person": cell_text("contact_person"),
                    "contact_info": cell_text("contact_info"),
                    "closing_raw": cell_text("closing_raw"),
                    "detail_url": detail_url,
                    "discovered_url": discovered_url,
                    "section_status": bucket,
                    "source_page_url": source_url,
                }
            )

    return rows_out


def discover_follow_links(html: str, source_url: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    seen: set[str] = set()

    text_signals = (
        "history",
        "archive",
        "year",
        "past",
        "open",
        "currently open",
        "unawarded",
        "awarded",
        "tender",
        "listing",
        "last 5 years",
        "bids",
    )
    href_signals = (
        "history",
        "archive",
        "year",
        "op=",
        "tender",
        "award",
        "unaward",
        "list",
        "default.aspx",
        "current",
    )

    for a in soup.find_all("a", href=True):
        raw_href = (a.get("href") or "").strip()
        if not raw_href:
            continue

        full = absolute_url(source_url, raw_href)
        if not is_same_domain(full):
            continue
        if not is_probably_html_link(full):
            continue

        anchor_text = normalize_ws(a.get_text(" ", strip=True)).lower()
        combined = f"{anchor_text} {raw_href.lower()}"
        looks_relevant = any(s in combined for s in text_signals) or any(s in raw_href.lower() for s in href_signals)

        if not looks_relevant:
            continue
        if full in seen:
            continue

        seen.add(full)
        found.append(full)

    return found


class HistoryCrawlerDB:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()
        self.ensure_columns()

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            PRAGMA foreign_keys = ON;

            CREATE TABLE IF NOT EXISTS tenders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reference TEXT NOT NULL UNIQUE,
                detail_url TEXT,
                description TEXT,
                location_fob TEXT,
                issued_date TEXT,
                contact_person TEXT,
                contact_info TEXT,
                closing_raw TEXT,
                section_status TEXT DEFAULT 'unknown',
                source_page_url TEXT,
                discovered_url TEXT,
                current_url TEXT,
                first_seen_utc TEXT,
                last_seen_utc TEXT,
                detail_scraped_utc TEXT,
                pdf_path TEXT,
                extracted_text_path TEXT,
                has_award_info INTEGER DEFAULT 0,
                first_discovered_page_url TEXT,
                first_discovered_utc TEXT,
                last_indexed_utc TEXT
            );

            CREATE TABLE IF NOT EXISTS tender_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tender_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                old_section_status TEXT,
                new_section_status TEXT,
                event_utc TEXT NOT NULL,
                notes TEXT,
                FOREIGN KEY(tender_id) REFERENCES tenders(id)
            );

            CREATE TABLE IF NOT EXISTS crawl_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                page_type TEXT,
                discovered_from_url TEXT,
                fetched_utc TEXT,
                http_status INTEGER,
                title TEXT,
                notes TEXT
            );
            """
        )
        self.conn.commit()

    def ensure_columns(self) -> None:
        tender_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tenders)")}
        needed_tenders = {
            "detail_url": "TEXT",
            "description": "TEXT",
            "location_fob": "TEXT",
            "issued_date": "TEXT",
            "contact_person": "TEXT",
            "contact_info": "TEXT",
            "closing_raw": "TEXT",
            "section_status": "TEXT DEFAULT 'unknown'",
            "source_page_url": "TEXT",
            "discovered_url": "TEXT",
            "first_seen_utc": "TEXT",
            "last_seen_utc": "TEXT",
            "first_discovered_page_url": "TEXT",
            "first_discovered_utc": "TEXT",
            "last_indexed_utc": "TEXT",
        }
        for col, decl in needed_tenders.items():
            if col not in tender_cols:
                self.conn.execute(f"ALTER TABLE tenders ADD COLUMN {col} {decl}")

        event_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tender_events)")}
        for col, decl in {
            "old_section_status": "TEXT",
            "new_section_status": "TEXT",
            "event_utc": "TEXT",
            "notes": "TEXT",
        }.items():
            if col not in event_cols:
                self.conn.execute(f"ALTER TABLE tender_events ADD COLUMN {col} {decl}")

        crawl_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(crawl_pages)")}
        for col, decl in {
            "url": "TEXT",
            "page_type": "TEXT",
            "discovered_from_url": "TEXT",
            "fetched_utc": "TEXT",
            "http_status": "INTEGER",
            "title": "TEXT",
            "notes": "TEXT",
        }.items():
            if col not in crawl_cols:
                self.conn.execute(f"ALTER TABLE crawl_pages ADD COLUMN {col} {decl}")

        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_crawl_pages_url_unique ON crawl_pages(url)")
        self.conn.commit()

    def upsert_crawl_page(self, row: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO crawl_pages (url, page_type, discovered_from_url, fetched_utc, http_status, title, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                page_type = excluded.page_type,
                discovered_from_url = COALESCE(crawl_pages.discovered_from_url, excluded.discovered_from_url),
                fetched_utc = excluded.fetched_utc,
                http_status = excluded.http_status,
                title = excluded.title,
                notes = excluded.notes
            """,
            (
                row.get("url", ""),
                row.get("page_type", ""),
                row.get("discovered_from_url", ""),
                row.get("fetched_utc", ""),
                row.get("http_status", 0),
                row.get("title", ""),
                row.get("notes", ""),
            ),
        )
        self.conn.commit()

    def add_event(self, tender_id: int, event_type: str, old_status: str, new_status: str, notes: str) -> None:
        self.conn.execute(
            """
            INSERT INTO tender_events (tender_id, event_type, old_section_status, new_section_status, event_utc, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tender_id, event_type, old_status, new_status, utc_now(), notes),
        )

    def upsert_tender(self, row: dict) -> int:
        existing = self.conn.execute("SELECT * FROM tenders WHERE reference = ?", (row["reference"],)).fetchone()

        now = utc_now()
        if existing is None:
            cur = self.conn.execute(
                """
                INSERT INTO tenders (
                    reference, detail_url, description, location_fob, issued_date,
                    contact_person, contact_info, closing_raw, section_status,
                    source_page_url, discovered_url,
                    first_seen_utc, last_seen_utc,
                    first_discovered_page_url, first_discovered_utc, last_indexed_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row.get("reference", ""),
                    row.get("detail_url", ""),
                    row.get("description", ""),
                    row.get("location_fob", ""),
                    row.get("issued_date", ""),
                    row.get("contact_person", ""),
                    row.get("contact_info", ""),
                    row.get("closing_raw", ""),
                    row.get("section_status", "unknown"),
                    row.get("source_page_url", ""),
                    row.get("discovered_url", ""),
                    now,
                    now,
                    row.get("source_page_url", ""),
                    now,
                    now,
                ),
            )
            tender_id = int(cur.lastrowid)
            self.add_event(
                tender_id=tender_id,
                event_type="new",
                old_status="",
                new_status=row.get("section_status", "unknown"),
                notes=f"First discovered from {row.get('source_page_url', '')}",
            )
            self.conn.commit()
            return tender_id

        old_status = normalize_ws(existing["section_status"] or "unknown").lower() or "unknown"
        new_status = normalize_ws(row.get("section_status", old_status)).lower() or old_status
        if new_status not in STATUS_VALUES:
            new_status = "unknown"

        def keep(old_val: str | None, incoming: str | None) -> str:
            incoming_norm = normalize_ws(incoming or "")
            if incoming_norm:
                return incoming_norm
            return normalize_ws(old_val or "")

        self.conn.execute(
            """
            UPDATE tenders
            SET detail_url = ?,
                description = ?,
                location_fob = ?,
                issued_date = ?,
                contact_person = ?,
                contact_info = ?,
                closing_raw = ?,
                section_status = ?,
                source_page_url = ?,
                discovered_url = ?,
                last_seen_utc = ?,
                last_indexed_utc = ?
            WHERE id = ?
            """,
            (
                keep(existing["detail_url"], row.get("detail_url", "")),
                keep(existing["description"], row.get("description", "")),
                keep(existing["location_fob"], row.get("location_fob", "")),
                keep(existing["issued_date"], row.get("issued_date", "")),
                keep(existing["contact_person"], row.get("contact_person", "")),
                keep(existing["contact_info"], row.get("contact_info", "")),
                keep(existing["closing_raw"], row.get("closing_raw", "")),
                new_status,
                keep(existing["source_page_url"], row.get("source_page_url", "")),
                keep(existing["discovered_url"], row.get("discovered_url", row.get("detail_url", ""))),
                now,
                now,
                existing["id"],
            ),
        )

        if old_status != new_status:
            self.add_event(
                tender_id=int(existing["id"]),
                event_type="status_change",
                old_status=old_status,
                new_status=new_status,
                notes=f"Source page: {row.get('source_page_url', '')}",
            )

        self.conn.commit()
        return int(existing["id"])

    def collect_summary(self) -> dict:
        status_rows = self.conn.execute(
            """
            SELECT COALESCE(section_status, 'unknown') AS section_status, COUNT(*) AS c
            FROM tenders
            GROUP BY COALESCE(section_status, 'unknown')
            ORDER BY c DESC
            """
        ).fetchall()

        summary = {
            "generated_utc": utc_now(),
            "total_tenders": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders").fetchone()["c"]),
            "total_open": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(section_status,'unknown')='open'").fetchone()["c"]),
            "total_unawarded": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(section_status,'unknown')='unawarded'").fetchone()["c"]),
            "total_awarded": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(section_status,'unknown')='awarded'").fetchone()["c"]),
            "total_unknown": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(section_status,'unknown')='unknown'").fetchone()["c"]),
            "with_pdf_path": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(pdf_path,'') != ''").fetchone()["c"]),
            "with_extracted_text": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(extracted_text_path,'') != ''").fetchone()["c"]),
            "with_award_info_flag": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(has_award_info,0)=1").fetchone()["c"]),
            "award_info_rows": int(self.conn.execute("SELECT COUNT(*) AS c FROM award_info").fetchone()["c"]),
            "vendor_registration_rows": int(self.conn.execute("SELECT COUNT(*) AS c FROM vendor_registrations").fetchone()["c"]),
            "missing_detail_url": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(detail_url,'') = ''").fetchone()["c"]),
            "missing_pdf_path": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(pdf_path,'') = ''").fetchone()["c"]),
            "missing_extracted_text_path": int(self.conn.execute("SELECT COUNT(*) AS c FROM tenders WHERE COALESCE(extracted_text_path,'') = ''").fetchone()["c"]),
            "awarded_missing_award_info": int(
                self.conn.execute(
                    """
                    SELECT COUNT(*) AS c
                    FROM tenders
                    WHERE COALESCE(section_status,'unknown')='awarded'
                      AND COALESCE(has_award_info,0)=0
                    """
                ).fetchone()["c"]
            ),
            "counts_by_section_status": {row["section_status"]: int(row["c"]) for row in status_rows},
        }
        return summary

    def export_coverage(self) -> tuple[Path, Path]:
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        master_csv = EXPORT_DIR / "tenders_master_index.csv"
        summary_json = EXPORT_DIR / "tender_coverage_summary.json"

        rows = self.conn.execute(
            """
            SELECT
                id,
                reference,
                section_status,
                description,
                detail_url,
                discovered_url,
                source_page_url,
                issued_date,
                closing_raw,
                location_fob,
                first_seen_utc,
                last_seen_utc,
                last_indexed_utc,
                pdf_path,
                extracted_text_path,
                has_award_info
            FROM tenders
            ORDER BY reference
            """
        ).fetchall()

        with master_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if rows:
                writer.writerow(rows[0].keys())
                for row in rows:
                    writer.writerow([row[k] for k in row.keys()])

        summary_json.write_text(json.dumps(self.collect_summary(), indent=2), encoding="utf-8")
        return master_csv, summary_json

    def close(self) -> None:
        self.conn.close()


def upsert_tender(row: dict) -> int:
    if ACTIVE_DB is None:
        raise RuntimeError("Database is not initialized")
    return ACTIVE_DB.upsert_tender(row)


def upsert_crawl_page(row: dict) -> None:
    if ACTIVE_DB is None:
        raise RuntimeError("Database is not initialized")
    ACTIVE_DB.upsert_crawl_page(row)


def crawl(max_pages: int, seed_home_only: bool, do_export: bool, do_report: bool) -> None:
    global ACTIVE_DB
    db = HistoryCrawlerDB(DB_PATH)
    ACTIVE_DB = db
    session = make_session()

    queue: deque[tuple[str, str]] = deque()
    visited: set[str] = set()
    refs_seen: set[str] = set()
    status_counter: Counter[str] = Counter()

    queue.append((canonicalize_url(BASE_URL), ""))

    stats = CrawlStats()

    while queue and stats.pages_crawled < max_pages:
        url, discovered_from = queue.popleft()
        url = canonicalize_url(url)

        if url in visited:
            continue
        if not is_same_domain(url):
            continue
        if not is_probably_html_link(url):
            continue

        visited.add(url)

        print(f"[crawl] ({stats.pages_crawled + 1}/{max_pages}) fetching: {url}")
        result = fetch_html(url, session)
        final_url = canonicalize_url(result.url or url)
        page_type = classify_page_type(result.html, final_url)

        upsert_crawl_page(
            {
                "url": final_url,
                "page_type": page_type,
                "discovered_from_url": discovered_from,
                "fetched_utc": utc_now(),
                "http_status": result.status_code,
                "title": result.title,
                "notes": result.error,
            }
        )

        stats.pages_crawled += 1

        if not result.html:
            print(f"  [skip] no HTML parsed. status={result.status_code} notes={result.error}")
            time.sleep(REQUEST_SLEEP_SECONDS)
            continue

        tender_rows = parse_listing_tables(result.html, final_url)
        print(f"  [parse] tenders found: {len(tender_rows)} | page_type={page_type}")

        for row in tender_rows:
            if not row.get("reference"):
                continue
            upsert_tender(row)
            stats.tender_rows_parsed += 1
            refs_seen.add(row["reference"])
            status_counter[row.get("section_status", "unknown")] += 1
            if not normalize_ws(row.get("detail_url", "")):
                stats.missing_detail_url += 1

        if not seed_home_only:
            follow_links = discover_follow_links(result.html, final_url)
            new_links = 0
            for link in follow_links:
                link_norm = canonicalize_url(link)
                if link_norm not in visited:
                    queue.append((link_norm, final_url))
                    new_links += 1
            print(f"  [queue] added_links={new_links} queue_size={len(queue)}")
        else:
            print("  [queue] seed-home-only mode enabled; not expanding beyond homepage")

        time.sleep(REQUEST_SLEEP_SECONDS)

    stats.unique_references_seen = len(refs_seen)

    print("\n[crawl-summary]")
    print(f"  total_pages_crawled: {stats.pages_crawled}")
    print(f"  total_tender_rows_parsed: {stats.tender_rows_parsed}")
    print(f"  unique_tender_references_found: {stats.unique_references_seen}")
    print(f"  missing_detail_url_count: {stats.missing_detail_url}")
    print(f"  counts_by_section_status: {dict(status_counter)}")

    if do_export:
        master_csv, summary_json = db.export_coverage()
        print(f"[export] wrote {master_csv}")
        print(f"[export] wrote {summary_json}")

    if do_report:
        summary = db.collect_summary()
        print("\n[db-report]")
        for key in [
            "total_tenders",
            "total_open",
            "total_unawarded",
            "total_awarded",
            "total_unknown",
            "with_pdf_path",
            "with_extracted_text",
            "award_info_rows",
            "vendor_registration_rows",
            "missing_detail_url",
        ]:
            print(f"  {key}: {summary[key]}")

    db.close()
    ACTIVE_DB = None


def run_export_only(do_report: bool) -> None:
    db = HistoryCrawlerDB(DB_PATH)
    try:
        master_csv, summary_json = db.export_coverage()
        print(f"[export] wrote {master_csv}")
        print(f"[export] wrote {summary_json}")
        if do_report:
            summary = db.collect_summary()
            print(json.dumps(summary, indent=2))
    finally:
        db.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Crawl Nunavut Tenders listing/history pages into SQLite index")
    parser.add_argument("--max-pages", type=int, default=220, help="Maximum pages to crawl (default: 220)")
    parser.add_argument(
        "--seed-home-only",
        action="store_true",
        help="Only crawl the homepage seed page (do not follow discovered links)",
    )
    parser.add_argument("--export", action="store_true", help="Export master index CSV and coverage summary JSON")
    parser.add_argument("--report", action="store_true", help="Print database coverage report")
    parser.add_argument("--export-only", action="store_true", help="Do not crawl; only export and optionally report")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.export_only:
        run_export_only(do_report=bool(args.report))
        return

    max_pages = max(1, int(args.max_pages))
    crawl(
        max_pages=max_pages,
        seed_home_only=bool(args.seed_home_only),
        do_export=bool(args.export),
        do_report=bool(args.report),
    )


if __name__ == "__main__":
    main()
