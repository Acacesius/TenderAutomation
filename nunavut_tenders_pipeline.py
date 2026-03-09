#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from config import settings, validate_required_profile

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None


BASE_URL = settings.base_url
HOME_URL = BASE_URL
AUTH_FILE = settings.auth_file
DB_PATH = str(settings.db_path)
COMPANY_EMAIL = settings.company_email
COMPANY_NAME = settings.company_name
CONTACT_PERSON = settings.contact_person

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

DATA_DIR = settings.data_dir
DOC_DIR = settings.documents_dir
TEXT_DIR = settings.extracted_text_dir
EXPORT_DIR = settings.exports_dir

for d in [DATA_DIR, DOC_DIR, TEXT_DIR, EXPORT_DIR]:
    d.mkdir(parents=True, exist_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def slugify(value: str) -> str:
    value = normalize_ws(value)
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    return value.strip("_") or "item"


def infer_tender_type(reference: str) -> str:
    ref_upper = normalize_ws(reference).upper()
    tokens = re.findall(r"[A-Z]{2,10}", ref_upper)
    preferred = {"RFP", "RFT", "RFEI", "RFQ", "RFSO", "RFI", "EOI", "ITT", "ITB", "CT"}
    for token in tokens:
        if token in preferred:
            return token
    if tokens:
        return tokens[0]
    return ""


def canonicalize_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    path = re.sub(r"/+", "/", parsed.path or "/")
    if not path:
        path = "/"
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def absolute_url(url: str) -> str:
    return canonicalize_url(urljoin(BASE_URL, url or ""))


def is_same_domain(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"nunavuttenders.ca", "www.nunavuttenders.ca"}


def is_probably_html_link(url: str) -> bool:
    lowered = (url or "").lower().strip()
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


def classify_status_from_text(text: str, fallback: str = "unknown") -> str:
    t = normalize_ws(text).lower()
    if "unaward" in t:
        return "unawarded"
    if "award" in t:
        return "awarded"
    if "open" in t or "currently" in t:
        return "open"
    return fallback if fallback in {"open", "unawarded", "awarded", "unknown"} else "unknown"


def yesno_from_cell_text(text: str) -> str:
    t = normalize_ws(text).lower()
    if not t:
        return ""
    if "yes" in t or "true" in t or "checked" in t:
        return "yes"
    if "no" in t or "false" in t:
        return "no"
    return t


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


class TenderDB:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.init_schema()
        self.ensure_columns()

    def init_schema(self):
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

            CREATE TABLE IF NOT EXISTS award_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tender_id INTEGER NOT NULL UNIQUE,
                reference TEXT,
                award_ref_number TEXT,
                award_description TEXT,
                location_fob TEXT,
                vendor_name TEXT,
                vendor_is_nni TEXT,
                vendor_is_nti TEXT,
                vendor_is_local TEXT,
                nni_adjustment TEXT,
                significant_subcontracting TEXT,
                award_date TEXT,
                award_value TEXT,
                bid_analysis_url TEXT,
                bid_analysis_path TEXT,
                scraped_utc TEXT,
                FOREIGN KEY(tender_id) REFERENCES tenders(id)
            );

            CREATE TABLE IF NOT EXISTS vendor_registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tender_id INTEGER NOT NULL,
                vendor_name TEXT,
                email_address TEXT,
                contact_person TEXT,
                phone_number TEXT,
                scraped_utc TEXT,
                UNIQUE(tender_id, vendor_name, email_address, contact_person, phone_number),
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

    def ensure_columns(self):
        existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(tenders)")}
        needed = {
            "section_status": "TEXT DEFAULT 'unknown'",
            "source_page_url": "TEXT",
            "discovered_url": "TEXT",
            "current_url": "TEXT",
            "first_seen_utc": "TEXT",
            "last_seen_utc": "TEXT",
            "detail_scraped_utc": "TEXT",
            "pdf_path": "TEXT",
            "extracted_text_path": "TEXT",
            "has_award_info": "INTEGER DEFAULT 0",
            "location_fob": "TEXT",
            "issued_date": "TEXT",
            "contact_person": "TEXT",
            "contact_info": "TEXT",
            "closing_raw": "TEXT",
            "first_discovered_page_url": "TEXT",
            "first_discovered_utc": "TEXT",
            "last_indexed_utc": "TEXT",
        }
        for col, decl in needed.items():
            if col not in existing:
                self.conn.execute(f"ALTER TABLE tenders ADD COLUMN {col} {decl}")

        crawl_existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(crawl_pages)")}
        for col, decl in {
            "url": "TEXT",
            "page_type": "TEXT",
            "discovered_from_url": "TEXT",
            "fetched_utc": "TEXT",
            "http_status": "INTEGER",
            "title": "TEXT",
            "notes": "TEXT",
        }.items():
            if col not in crawl_existing:
                self.conn.execute(f"ALTER TABLE crawl_pages ADD COLUMN {col} {decl}")

        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_crawl_pages_url_unique ON crawl_pages(url)")
        self.conn.commit()

    def add_event(self, tender_id: int, event_type: str, old_status: str, new_status: str, notes: str):
        self.conn.execute(
            """
            INSERT INTO tender_events (tender_id, event_type, old_section_status, new_section_status, event_utc, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tender_id, event_type, old_status, new_status, utc_now(), notes),
        )

    def upsert_crawl_page(self, row: dict):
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

    def upsert_tender(self, row: dict) -> int:
        existing = self.conn.execute(
            "SELECT * FROM tenders WHERE reference = ?",
            (row["reference"],),
        ).fetchone()

        now = utc_now()

        if existing is None:
            cur = self.conn.execute(
                """
                INSERT INTO tenders (
                    reference, detail_url, description, location_fob, issued_date,
                    contact_person, contact_info, closing_raw, section_status,
                    source_page_url, discovered_url, current_url,
                    first_seen_utc, last_seen_utc,
                    first_discovered_page_url, first_discovered_utc, last_indexed_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["reference"],
                    row.get("detail_url", ""),
                    row.get("description", ""),
                    row.get("location_fob", ""),
                    row.get("issued_date", ""),
                    row.get("contact_person", ""),
                    row.get("contact_info", ""),
                    row.get("closing_raw", ""),
                    row.get("section_status", "unknown"),
                    row.get("source_page_url", HOME_URL),
                    row.get("discovered_url", row.get("detail_url", "")),
                    row.get("current_url", ""),
                    now,
                    now,
                    row.get("source_page_url", HOME_URL),
                    now,
                    now,
                ),
            )
            tender_id = int(cur.lastrowid)
            self.add_event(tender_id, "new", "", row.get("section_status", "unknown"), "New tender discovered")
            self.conn.commit()
            return tender_id

        existing_keys = set(existing.keys())
        old_status = existing["section_status"] if "section_status" in existing_keys and existing["section_status"] else "unknown"
        new_status = row.get("section_status", old_status)

        def keep(old_val: str | None, incoming: str | None) -> str:
            inc = normalize_ws(incoming or "")
            if inc:
                return inc
            return normalize_ws(old_val or "")

        self.conn.execute(
            """
            UPDATE tenders
            SET detail_url = ?, description = ?, location_fob = ?, issued_date = ?,
                contact_person = ?, contact_info = ?, closing_raw = ?, section_status = ?,
                source_page_url = ?, discovered_url = ?, last_seen_utc = ?, last_indexed_utc = ?
            WHERE id = ?
            """,
            (
                keep(existing["detail_url"] if "detail_url" in existing_keys else "", row.get("detail_url", "")),
                keep(existing["description"] if "description" in existing_keys else "", row.get("description", "")),
                keep(existing["location_fob"] if "location_fob" in existing_keys else "", row.get("location_fob", "")),
                keep(existing["issued_date"] if "issued_date" in existing_keys else "", row.get("issued_date", "")),
                keep(existing["contact_person"] if "contact_person" in existing_keys else "", row.get("contact_person", "")),
                keep(existing["contact_info"] if "contact_info" in existing_keys else "", row.get("contact_info", "")),
                keep(existing["closing_raw"] if "closing_raw" in existing_keys else "", row.get("closing_raw", "")),
                new_status,
                keep(existing["source_page_url"] if "source_page_url" in existing_keys else "", row.get("source_page_url", HOME_URL)),
                keep(existing["discovered_url"] if "discovered_url" in existing_keys else "", row.get("discovered_url", row.get("detail_url", ""))),
                now,
                now,
                existing["id"],
            ),
        )

        if old_status != new_status:
            self.add_event(existing["id"], "status_change", old_status, new_status, "Section/status changed")

        self.conn.commit()
        return int(existing["id"])

    def update_detail_results(self, tender_id: int, current_url: str, pdf_path: str, text_path: str, has_award_info: bool):
        self.conn.execute(
            """
            UPDATE tenders
            SET current_url = ?, pdf_path = ?, extracted_text_path = ?, has_award_info = ?, detail_scraped_utc = ?
            WHERE id = ?
            """,
            (current_url, pdf_path, text_path, 1 if has_award_info else 0, utc_now(), tender_id),
        )
        self.conn.commit()

    def replace_vendor_registrations(self, tender_id: int, vendors: list[dict]):
        self.conn.execute("DELETE FROM vendor_registrations WHERE tender_id = ?", (tender_id,))
        for v in vendors:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO vendor_registrations (
                    tender_id, vendor_name, email_address, contact_person, phone_number, scraped_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    v.get("vendor_name", ""),
                    v.get("email_address", ""),
                    v.get("contact_person", ""),
                    v.get("phone_number", ""),
                    utc_now(),
                ),
            )
        self.conn.commit()

    def upsert_award_info(self, tender_id: int, reference: str, award: dict):
        self.conn.execute(
            """
            INSERT INTO award_info (
                tender_id, reference, award_ref_number, award_description, location_fob,
                vendor_name, vendor_is_nni, vendor_is_nti, vendor_is_local,
                nni_adjustment, significant_subcontracting, award_date, award_value,
                bid_analysis_url, bid_analysis_path, scraped_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tender_id) DO UPDATE SET
                reference = excluded.reference,
                award_ref_number = excluded.award_ref_number,
                award_description = excluded.award_description,
                location_fob = excluded.location_fob,
                vendor_name = excluded.vendor_name,
                vendor_is_nni = excluded.vendor_is_nni,
                vendor_is_nti = excluded.vendor_is_nti,
                vendor_is_local = excluded.vendor_is_local,
                nni_adjustment = excluded.nni_adjustment,
                significant_subcontracting = excluded.significant_subcontracting,
                award_date = excluded.award_date,
                award_value = excluded.award_value,
                bid_analysis_url = excluded.bid_analysis_url,
                bid_analysis_path = excluded.bid_analysis_path,
                scraped_utc = excluded.scraped_utc
            """,
            (
                tender_id,
                reference,
                award.get("Ref. Number", ""),
                award.get("Description", ""),
                award.get("Location / FOB Point", ""),
                award.get("Vendor", ""),
                award.get("Vendor is NNI", ""),
                award.get("Vendor is NTI", ""),
                award.get("Vendor is Local", ""),
                award.get("NNI Adjustment?", ""),
                award.get("Sig. Subcontracting?", ""),
                award.get("Award Date", ""),
                award.get("Award Value", ""),
                award.get("Bid Analysis URL", ""),
                award.get("Bid Analysis Path", ""),
                utc_now(),
            ),
        )
        self.conn.commit()

    def get_tenders_for_detail_scrape(self, section: str | None, limit: int | None):
        query = """
            SELECT id, reference, detail_url, section_status, pdf_path, extracted_text_path
            FROM tenders
            WHERE detail_url IS NOT NULL AND detail_url != ''
        """
        params: list[str | int] = []
        if section:
            query += " AND section_status = ?"
            params.append(section)
        query += " ORDER BY id DESC"
        if limit:
            query += " LIMIT ?"
            params.append(limit)
        return self.conn.execute(query, params).fetchall()

    def export_csvs(self):
        def write_query(path: Path, query: str):
            rows = self.conn.execute(query).fetchall()
            with path.open("w", newline="", encoding="utf-8") as f:
                if not rows:
                    return
                writer = csv.writer(f)
                writer.writerow(rows[0].keys())
                for r in rows:
                    writer.writerow([r[k] for k in r.keys()])

        write_query(EXPORT_DIR / "tenders_open.csv", "SELECT * FROM tenders WHERE section_status = 'open' ORDER BY id DESC")
        write_query(EXPORT_DIR / "tenders_unawarded.csv", "SELECT * FROM tenders WHERE section_status = 'unawarded' ORDER BY id DESC")
        write_query(EXPORT_DIR / "tenders_awarded.csv", "SELECT * FROM tenders WHERE section_status = 'awarded' OR has_award_info = 1 ORDER BY id DESC")
        write_query(EXPORT_DIR / "award_info.csv", "SELECT * FROM award_info ORDER BY id DESC")
        write_query(EXPORT_DIR / "vendor_registrations.csv", "SELECT * FROM vendor_registrations ORDER BY id DESC")

    def coverage_summary(self) -> dict:
        section_rows = self.conn.execute(
            """
            SELECT COALESCE(section_status, 'unknown') AS section_status, COUNT(*) AS c
            FROM tenders
            GROUP BY COALESCE(section_status, 'unknown')
            ORDER BY c DESC
            """
        ).fetchall()
        return {
            "generated_utc": utc_now(),
            "total_tenders": int(self.conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]),
            "total_open": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(section_status,'unknown')='open'").fetchone()[0]),
            "total_unawarded": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(section_status,'unknown')='unawarded'").fetchone()[0]),
            "total_awarded": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(section_status,'unknown')='awarded'").fetchone()[0]),
            "total_unknown": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(section_status,'unknown')='unknown'").fetchone()[0]),
            "with_pdf_path": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(pdf_path,'')!=''").fetchone()[0]),
            "with_extracted_text": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(extracted_text_path,'')!=''").fetchone()[0]),
            "with_award_info": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(has_award_info,0)=1").fetchone()[0]),
            "award_info_rows": int(self.conn.execute("SELECT COUNT(*) FROM award_info").fetchone()[0]),
            "vendor_registration_rows": int(self.conn.execute("SELECT COUNT(*) FROM vendor_registrations").fetchone()[0]),
            "missing_detail_url": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(detail_url,'')=''").fetchone()[0]),
            "missing_pdf_path": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(pdf_path,'')=''").fetchone()[0]),
            "missing_extracted_text_path": int(self.conn.execute("SELECT COUNT(*) FROM tenders WHERE COALESCE(extracted_text_path,'')=''").fetchone()[0]),
            "awarded_missing_award_info": int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM tenders WHERE COALESCE(section_status,'unknown')='awarded' AND COALESCE(has_award_info,0)=0"
                ).fetchone()[0]
            ),
            "counts_by_section_status": {r["section_status"]: int(r["c"]) for r in section_rows},
        }

    def export_coverage(self):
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

        master_path = EXPORT_DIR / "tenders_master_index.csv"
        summary_path = EXPORT_DIR / "tender_coverage_summary.json"

        with master_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if rows:
                writer.writerow(rows[0].keys())
                for r in rows:
                    writer.writerow([r[k] for k in r.keys()])

        summary_path.write_text(json.dumps(self.coverage_summary(), indent=2), encoding="utf-8")
        return master_path, summary_path

    def close(self):
        self.conn.close()


class ListingScraper:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch_page(self, url: str) -> tuple[str, str, int, str]:
        resp = self.session.get(url, timeout=30, allow_redirects=True)
        final_url = canonicalize_url(resp.url)
        html = resp.text or ""
        title = ""
        if html:
            soup = BeautifulSoup(html, "lxml")
            if soup.title:
                title = normalize_ws(soup.title.get_text(" ", strip=True))
        return final_url, html, resp.status_code, title

    def parse_listing_tables(self, html: str, source_url: str) -> list[dict]:
        soup = BeautifulSoup(html, "lxml")
        out: list[dict] = []
        seen_refs: set[str] = set()
        current_section = classify_status_from_text(source_url, fallback="unknown")

        for element in soup.find_all(["p", "div", "font", "b", "strong", "h1", "h2", "h3", "table"]):
            if element.name != "table":
                txt = normalize_ws(element.get_text(" ", strip=True)).lower()
                guess = classify_status_from_text(txt, fallback="unknown")
                if guess != "unknown":
                    current_section = guess
                continue

            rows = element.find_all("tr")
            if len(rows) < 2:
                continue

            header_cells = rows[0].find_all(["th", "td"])
            headers = [normalize_ws(c.get_text(" ", strip=True)) for c in header_cells]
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

            for tr in rows[1:]:
                cells = tr.find_all("td")
                if len(cells) < 2:
                    continue

                def cell_text(key: str) -> str:
                    idx = mapped.get(key)
                    if idx is None or idx >= len(cells):
                        return ""
                    return normalize_ws(cells[idx].get_text(" ", strip=True))

                ref_idx = mapped.get("reference", 0)
                if ref_idx >= len(cells):
                    continue

                ref_cell = cells[ref_idx]
                ref_anchor = ref_cell.find("a", href=True)
                reference = normalize_ws(ref_cell.get_text(" ", strip=True))
                if ref_anchor:
                    anchor_txt = normalize_ws(ref_anchor.get_text(" ", strip=True))
                    if anchor_txt:
                        reference = anchor_txt

                if not reference or reference in seen_refs:
                    continue
                seen_refs.add(reference)

                discovered_url = ""
                detail_url = ""
                if ref_anchor and ref_anchor.get("href"):
                    discovered_url = absolute_url(ref_anchor.get("href", ""))
                    if is_probably_html_link(discovered_url):
                        detail_url = discovered_url

                out.append(
                    {
                        "reference": reference,
                        "detail_url": detail_url,
                        "discovered_url": discovered_url,
                        "description": cell_text("description"),
                        "location_fob": cell_text("location_fob"),
                        "issued_date": cell_text("issued_date"),
                        "contact_person": cell_text("contact_person"),
                        "contact_info": cell_text("contact_info"),
                        "closing_raw": cell_text("closing_raw"),
                        "section_status": classify_status_from_text(
                            " ".join([current_section, source_url, cell_text("issued_date"), cell_text("closing_raw")]),
                            fallback=current_section,
                        ),
                        "source_page_url": source_url,
                    }
                )

        return out

    def discover_follow_links(self, html: str, source_url: str) -> list[str]:
        soup = BeautifulSoup(html, "lxml")
        found: list[str] = []
        seen: set[str] = set()

        text_signals = (
            "history",
            "archive",
            "year",
            "open",
            "unawarded",
            "awarded",
            "tender",
            "listing",
            "past",
            "last 5 years",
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
        )

        for a in soup.find_all("a", href=True):
            raw_href = (a.get("href") or "").strip()
            if not raw_href:
                continue
            if raw_href.lower().startswith("mailto:") or raw_href.lower().startswith("javascript:") or raw_href.startswith("#"):
                continue

            full = canonicalize_url(urljoin(source_url, raw_href))
            if not is_same_domain(full):
                continue
            if not is_probably_html_link(full):
                continue

            anchor_text = normalize_ws(a.get_text(" ", strip=True)).lower()
            combined = f"{anchor_text} {raw_href.lower()}"
            looks_relevant = any(s in combined for s in text_signals) or any(s in raw_href.lower() for s in href_signals)
            if not looks_relevant:
                continue

            if full not in seen:
                seen.add(full)
                found.append(full)

        return found

    def crawl_site(self, max_pages: int = 220, seed_home_only: bool = False) -> tuple[list[dict], list[dict], dict]:
        queue: deque[tuple[str, str]] = deque([(canonicalize_url(HOME_URL), "")])
        visited: set[str] = set()

        all_rows: list[dict] = []
        crawl_pages: list[dict] = []
        refs_seen: set[str] = set()
        status_counts: Counter[str] = Counter()

        while queue and len(crawl_pages) < max_pages:
            url, discovered_from = queue.popleft()
            url = canonicalize_url(url)
            if url in visited:
                continue
            if not is_same_domain(url) or not is_probably_html_link(url):
                continue

            visited.add(url)

            try:
                final_url, html, status_code, title = self.fetch_page(url)
                page_note = ""
            except Exception as exc:
                final_url, html, status_code, title = url, "", 0, ""
                page_note = str(exc)

            crawl_pages.append(
                {
                    "url": final_url,
                    "page_type": classify_status_from_text(f"{final_url} {title}", fallback="listing"),
                    "discovered_from_url": discovered_from,
                    "fetched_utc": utc_now(),
                    "http_status": status_code,
                    "title": title,
                    "notes": page_note,
                }
            )

            if html:
                parsed = self.parse_listing_tables(html, final_url)
                all_rows.extend(parsed)
                for row in parsed:
                    refs_seen.add(row.get("reference", ""))
                    status_counts[row.get("section_status", "unknown")] += 1

                if not seed_home_only:
                    for link in self.discover_follow_links(html, final_url):
                        if link not in visited:
                            queue.append((link, final_url))

            time.sleep(0.3)

        stats = {
            "total_pages_crawled": len(crawl_pages),
            "total_tender_rows_parsed": len(all_rows),
            "unique_tender_references_found": len([r for r in refs_seen if r]),
            "counts_by_section_status": dict(status_counts),
            "missing_detail_url_count": sum(1 for r in all_rows if not normalize_ws(r.get("detail_url", ""))),
        }
        return all_rows, crawl_pages, stats


class DetailScraper:
    def __init__(self, auth_file: str, company_email: str, company_name: str = "", contact_person: str = ""):
        self.auth_file = auth_file
        self.company_email = company_email
        self.company_name = normalize_ws(company_name).lower()
        self.contact_person = normalize_ws(contact_person).lower()

    def open_page(self, page, url: str) -> bool:
        url = absolute_url(url)
        for wait_until in ["domcontentloaded", "load", "commit"]:
            try:
                page.goto(url, timeout=20000, wait_until=wait_until)
                page.wait_for_timeout(1800)
                return True
            except PlaywrightTimeoutError:
                continue
            except Exception:
                continue
        return False

    def _body_text(self, page) -> str:
        try:
            return normalize_ws(page.locator("body").inner_text())
        except Exception:
            return ""

    def _log(self, message: str) -> None:
        print(f"[detail] {message}")

    def _autofill_confirmed(self, body_text: str) -> bool:
        body = (body_text or "").lower()
        targets = [x for x in [self.company_name, self.contact_person] if x]
        if targets:
            return any(t in body for t in targets)
        return bool(self.company_email and self.company_email.lower() in body)

    def has_visible_document_link(self, page) -> bool:
        try:
            if page.locator("text=The Document:").count() > 0:
                return True
            if page.locator("text=Download Addendum").count() > 0:
                return True
        except Exception:
            pass

        try:
            links = page.locator("a")
            for i in range(min(links.count(), 250)):
                link = links.nth(i)
                href = (link.get_attribute("href") or "").strip()
                text = normalize_ws(link.inner_text()).lower()
                href_l = href.lower()
                if ".pdf" in text or ".pdf" in href_l:
                    return True
                if "__dopostback(" in href_l:
                    return True
                if "document" in text and ("download" in text or "view" in text):
                    return True
        except Exception:
            pass

        body = self._body_text(page).lower()
        return "the document:" in body or "download addendum" in body

    def trigger_autofill_and_submit(self, page) -> bool:
        email_selectors = [
            "input[name*='email' i]",
            "input[id*='email' i]",
            "input[type='email']",
            "input[type='text']",
        ]

        email_input = None
        for sel in email_selectors:
            loc = page.locator(sel)
            if loc.count() > 0:
                email_input = loc.first
                break

        if email_input is None:
            return False

        try:
            email_input.click(timeout=1500)
            email_input.fill("")
            email_input.type(self.company_email, delay=35)
            page.wait_for_timeout(500)
            email_input.press("Enter")
            page.wait_for_timeout(2000)
        except Exception:
            return False

        if self.has_visible_document_link(page):
            self._log("document link already visible after autofill; skipping submit")
            return True

        body = self._body_text(page)
        if not self._autofill_confirmed(body):
            second_field_selectors = [
                "input[name*='company' i]",
                "input[name*='contact' i]",
                "input[name*='telephone' i]",
                "input[name*='address' i]",
                "input[type='text']",
            ]
            for sel in second_field_selectors:
                loc = page.locator(sel)
                for i in range(loc.count()):
                    try:
                        loc.nth(i).click(timeout=1000)
                        page.wait_for_timeout(1000)
                        try:
                            loc.nth(i).press("Tab")
                        except Exception:
                            pass
                        page.wait_for_timeout(700)
                        body = self._body_text(page)
                        if self._autofill_confirmed(body):
                            break
                        if self.has_visible_document_link(page):
                            self._log("document link became visible after field blur; skipping submit")
                            return True
                    except Exception:
                        continue
                if self._autofill_confirmed(body):
                    break

        if self.has_visible_document_link(page):
            self._log("document link visible before submit fallback; skipping submit")
            return True

        submit_clicked = False
        for sel in ["input[type='submit']", "button[type='submit']", "text=Submit"]:
            try:
                loc = page.locator(sel)
                if loc.count() > 0:
                    disabled = loc.first.get_attribute("disabled")
                    if disabled is None:
                        loc.first.click(timeout=1500)
                        page.wait_for_timeout(2200)
                        self._log(f"submit fallback clicked via selector: {sel}")
                        submit_clicked = True
                        break
            except Exception:
                continue

        pdf_ready = self.has_visible_document_link(page)

        return submit_clicked or pdf_ready

    def extract_vendor_registrations(self, page) -> list[dict]:
        vendors = []
        for table in page.locator("table").all():
            try:
                text = normalize_ws(table.inner_text()).lower()
            except Exception:
                continue

            if "company name" in text and "email address" in text and "contact person" in text:
                rows = table.locator("tr")
                for i in range(1, rows.count()):
                    cols = rows.nth(i).locator("td")
                    if cols.count() < 4:
                        continue
                    row = [normalize_ws(cols.nth(j).inner_text()) for j in range(cols.count())]
                    if any(row):
                        vendors.append(
                            {
                                "vendor_name": row[0] if len(row) > 0 else "",
                                "email_address": row[1] if len(row) > 1 else "",
                                "contact_person": row[2] if len(row) > 2 else "",
                                "phone_number": row[3] if len(row) > 3 else "",
                            }
                        )
                break
        return vendors

    def extract_award_info(self, page) -> dict:
        award = {}
        body_text = self._body_text(page).lower()
        if "award information" not in body_text:
            return award

        for table in page.locator("table").all():
            try:
                rows = table.locator("tr")
                tmp = {}
                for i in range(rows.count()):
                    cols = rows.nth(i).locator("td")
                    if cols.count() < 2:
                        continue
                    key = normalize_ws(cols.nth(0).inner_text())
                    val = normalize_ws(cols.nth(1).inner_text())

                    link = cols.nth(1).locator("a")
                    if link.count() > 0:
                        href = link.first.get_attribute("href") or ""
                        if key.lower() == "bid analysis":
                            tmp["Bid Analysis URL"] = absolute_url(href)

                    if key:
                        tmp[key] = val

                keys_flat = " | ".join(tmp.keys()).lower()
                if "award date" in keys_flat and "award value" in keys_flat and "vendor" in keys_flat:
                    award = tmp
                    break
            except Exception:
                continue

        for k in ["Vendor is NNI", "Vendor is NTI", "Vendor is Local", "NNI Adjustment?", "Sig. Subcontracting?"]:
            if k in award:
                award[k] = yesno_from_cell_text(award[k])

        return award

    def save_response_pdf(self, context, pdf_url: str, out_path: Path) -> bool:
        try:
            resp = context.request.get(pdf_url, timeout=20000)
            if resp.ok:
                body = resp.body()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "application/pdf" in ctype or body.startswith(b"%PDF"):
                    out_path.write_bytes(body)
                    return True
        except Exception:
            pass

        try:
            resp2 = requests.get(pdf_url, timeout=20, headers={"User-Agent": USER_AGENT}, allow_redirects=True)
            if resp2.ok:
                ctype2 = (resp2.headers.get("content-type") or "").lower()
                if "application/pdf" in ctype2 or resp2.content.startswith(b"%PDF"):
                    out_path.write_bytes(resp2.content)
                    return True
        except Exception:
            return False
        return False

    def _is_pdf_like_href(self, href: str, text: str) -> bool:
        href_l = (href or "").lower()
        text_l = (text or "").lower()
        if ".pdf" in href_l or ".pdf" in text_l:
            return True
        if "__dopostback(" in href_l:
            return True
        if "the document" in text_l:
            return True
        if "download" in text_l and "document" in text_l:
            return True
        if "bid analysis" in text_l:
            return True
        return False

    def _extract_postback_args(self, href: str) -> tuple[str, str] | None:
        m = re.search(r"__doPostBack\('([^']*)','([^']*)'\)", href or "", flags=re.IGNORECASE)
        if not m:
            return None
        return m.group(1), m.group(2)

    def _build_tender_file_stem(self, reference: str, tender_id: int | None = None, tender_type: str = "") -> str:
        ref = normalize_ws(reference)
        ref_slug = slugify(ref)
        tt = (tender_type or infer_tender_type(ref)).strip().upper()
        if tt and not ref_slug.upper().startswith(f"{tt}_") and ref_slug.upper() != tt:
            stem = f"{tt}_{ref_slug}"
        else:
            stem = ref_slug
        if tender_id and not stem:
            stem = f"tender_{int(tender_id)}"
        return stem or (f"tender_{int(tender_id)}" if tender_id else "tender")

    def _resolve_existing_path(self, path_str: str) -> Path | None:
        clean = normalize_ws(path_str)
        if not clean:
            return None
        p = Path(clean)
        if p.exists() and p.is_file():
            return p
        return None

    def _choose_output_path(
        self,
        base_dir: Path,
        preferred_stem: str,
        ext: str,
        tender_id: int | None = None,
        legacy_stems: list[str] | None = None,
    ) -> Path:
        for stem in [s for s in (legacy_stems or []) if s and s != preferred_stem]:
            existing = base_dir / f"{stem}{ext}"
            if existing.exists() and existing.is_file():
                return existing

        primary = base_dir / f"{preferred_stem}{ext}"
        if not primary.exists() and tender_id is None:
            return primary
        if not primary.exists() and tender_id is not None:
            return primary
        if tender_id:
            with_id = base_dir / f"{preferred_stem}_{int(tender_id)}{ext}"
            if not with_id.exists():
                return with_id
            if with_id.exists() and with_id.is_file():
                return with_id
        if primary.exists() and primary.is_file():
            return primary
        n = 2
        while True:
            candidate = base_dir / f"{preferred_stem}_{n}{ext}"
            if not candidate.exists():
                return candidate
            n += 1

    def _capture_popup_pdf(self, page, out: Path, click_fn) -> bool:
        pdf_page = None
        try:
            with page.context.expect_page(timeout=7000) as popup_info:
                click_fn()
            pdf_page = popup_info.value
            try:
                pdf_page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            pdf_page.wait_for_timeout(1500)
            popup_url = pdf_page.url
            if popup_url and self.save_response_pdf(page.context, popup_url, out):
                self._log(f"pdf branch succeeded: popup/new-tab -> {popup_url}")
                return True
        except Exception:
            return False
        finally:
            try:
                pdf_page.close()
            except Exception:
                pass
        return False

    def _capture_download_pdf(self, page, out: Path, click_fn) -> bool:
        try:
            with page.expect_download(timeout=7000) as dl_info:
                click_fn()
            download = dl_info.value
            download.save_as(out)
            self._log("pdf branch succeeded: browser download event")
            return True
        except Exception:
            return False

    def _postback_open_and_capture(self, page, target: str, argument: str, out: Path) -> bool:
        js = f"__doPostBack('{target}','{argument}')"
        if self._capture_popup_pdf(page, out, lambda: page.evaluate(js)):
            self._log(f"pdf branch succeeded: postback popup target={target} arg={argument}")
            return True
        if self._capture_download_pdf(page, out, lambda: page.evaluate(js)):
            self._log(f"pdf branch succeeded: postback download target={target} arg={argument}")
            return True
        try:
            page.evaluate(js)
            page.wait_for_timeout(1800)
            if self.save_response_pdf(page.context, page.url, out):
                self._log(f"pdf branch succeeded: postback current-url -> {page.url}")
                return True
        except Exception:
            pass
        return False

    def _first_document_candidate_index(self, page) -> int | None:
        links = page.locator("a")
        count = links.count()
        for i in range(count):
            link = links.nth(i)
            try:
                text = normalize_ws(link.inner_text())
                href = link.get_attribute("href") or ""
            except Exception:
                continue
            if self._is_pdf_like_href(href, text):
                return i
        return None

    def download_first_pdf(self, page, tender_row: sqlite3.Row) -> Path | None:
        reference = str(tender_row["reference"])
        tender_id = int(tender_row["id"]) if tender_row["id"] is not None else None
        existing_pdf = self._resolve_existing_path(str(tender_row["pdf_path"] or ""))
        if existing_pdf:
            return existing_pdf

        preferred_stem = self._build_tender_file_stem(reference=reference, tender_id=tender_id)
        legacy_stem = slugify(reference)
        out = self._choose_output_path(
            base_dir=DOC_DIR,
            preferred_stem=preferred_stem,
            ext=".pdf",
            tender_id=tender_id,
            legacy_stems=[legacy_stem],
        )
        links = page.locator("a")
        count = links.count()

        for i in range(count):
            link = links.nth(i)
            try:
                text = normalize_ws(link.inner_text())
                href = link.get_attribute("href") or ""
            except Exception:
                continue

            if not self._is_pdf_like_href(href, text):
                continue

            abs_href = absolute_url(href)
            href_l = href.lower()

            if "javascript:" not in href_l and href.strip():
                if self.save_response_pdf(page.context, abs_href, out):
                    self._log(f"pdf branch succeeded: direct URL -> {abs_href}")
                    return out

            if self._capture_popup_pdf(page, out, lambda: link.click()):
                return out

            if self._capture_download_pdf(page, out, lambda: link.click()):
                return out

            pb = self._extract_postback_args(href)
            if pb:
                target, argument = pb
                if self._postback_open_and_capture(page, target, argument, out):
                    self._log(f"pdf branch succeeded: postback href -> {target},{argument}")
                    return out

            try:
                link.click(timeout=1500)
                page.wait_for_timeout(1500)
                if self.save_response_pdf(page.context, page.url, out):
                    self._log(f"pdf branch succeeded: current page URL after click -> {page.url}")
                    return out
            except Exception:
                pass

        idx = self._first_document_candidate_index(page)
        if idx is not None:
            link = links.nth(idx)
            try:
                href = link.get_attribute("href") or ""
            except Exception:
                href = ""
            pb2 = self._extract_postback_args(href)
            if pb2 and self._postback_open_and_capture(page, pb2[0], pb2[1], out):
                self._log(f"pdf branch succeeded: postback fallback -> {pb2[0]},{pb2[1]}")
                return out

        self._log("pdf download failed: no branch succeeded")

        return None

    def extract_text_from_pdf(self, pdf_path: Path, tender_row: sqlite3.Row) -> Path | None:
        if fitz is None:
            return None

        existing_text = self._resolve_existing_path(str(tender_row["extracted_text_path"] or ""))
        if existing_text:
            return existing_text

        chunks = []
        doc = fitz.open(pdf_path)
        try:
            for idx, pg in enumerate(doc, start=1):
                text = pg.get_text("text").strip()
                if text:
                    chunks.append(f"===== PAGE {idx} =====\n{text}")
        finally:
            doc.close()

        if not chunks:
            return None

        reference = str(tender_row["reference"])
        tender_id = int(tender_row["id"]) if tender_row["id"] is not None else None
        preferred_stem = self._build_tender_file_stem(reference=reference, tender_id=tender_id)
        out = self._choose_output_path(
            base_dir=TEXT_DIR,
            preferred_stem=preferred_stem,
            ext=".txt",
            tender_id=tender_id,
            legacy_stems=[pdf_path.stem, slugify(reference)],
        )
        if out.exists() and out.is_file() and out.stat().st_size > 0:
            return out
        out.write_text("\n\n".join(chunks), encoding="utf-8")
        return out

    def maybe_download_bid_analysis(self, page, reference: str, award: dict) -> str:
        url = award.get("Bid Analysis URL", "")
        if not url:
            return ""

        out = DOC_DIR / f"{slugify(reference)}_bid_analysis.pdf"

        if ".pdf" in url.lower():
            if self.save_response_pdf(page.context, absolute_url(url), out):
                return str(out)

        links = page.locator("a")
        for i in range(links.count()):
            try:
                t = normalize_ws(links.nth(i).inner_text()).lower()
            except Exception:
                continue
            if "bid analysis" not in t:
                continue
            try:
                with page.context.expect_page(timeout=6000) as popup_info:
                    links.nth(i).click()
                p2 = popup_info.value
                p2.wait_for_load_state("domcontentloaded", timeout=10000)
                p2.wait_for_timeout(1200)
                pdf_url = p2.url
                p2.close()
                if ".pdf" in pdf_url.lower():
                    if self.save_response_pdf(page.context, pdf_url, out):
                        return str(out)
            except Exception:
                continue

        return ""

    def scrape_one(self, context, tender_row: sqlite3.Row) -> dict:
        page = context.new_page()
        try:
            ok = self.open_page(page, tender_row["detail_url"])
            if not ok:
                return {"ok": False, "current_url": "", "vendors": [], "pdf_path": "", "text_path": "", "award": {}}

            self.trigger_autofill_and_submit(page)
            page.wait_for_timeout(1500)

            current_url = page.url
            vendors = self.extract_vendor_registrations(page)
            award = self.extract_award_info(page)

            pdf_path = self.download_first_pdf(page, tender_row)
            text_path = self.extract_text_from_pdf(pdf_path, tender_row) if pdf_path else None

            if award:
                bid_analysis_path = self.maybe_download_bid_analysis(page, tender_row["reference"], award)
                if bid_analysis_path:
                    award["Bid Analysis Path"] = bid_analysis_path

            return {
                "ok": True,
                "current_url": current_url,
                "vendors": vendors,
                "pdf_path": str(pdf_path) if pdf_path else "",
                "text_path": str(text_path) if text_path else "",
                "award": award,
            }
        finally:
            page.close()


def cmd_sync_list(db: TenderDB, max_pages: int, seed_home_only: bool):
    scraper = ListingScraper()
    rows, crawl_pages, crawl_stats = scraper.crawl_site(max_pages=max_pages, seed_home_only=seed_home_only)
    print(f"Found {len(rows)} tender rows while crawling {len(crawl_pages)} pages")

    counts = {"open": 0, "unawarded": 0, "awarded": 0, "unknown": 0}
    unique_refs: set[str] = set()

    for page in crawl_pages:
        db.upsert_crawl_page(page)

    for row in rows:
        if not row.get("reference"):
            continue
        unique_refs.add(row["reference"])
        db.upsert_tender(row)
        status = row.get("section_status", "unknown")
        counts[status] = counts.get(status, 0) + 1

    print("Section counts from parsed rows:")
    for k, v in counts.items():
        print(f"  {k}: {v}")

    print("Crawl coverage stats:")
    print(f"  total pages crawled: {crawl_stats['total_pages_crawled']}")
    print(f"  total tender rows parsed: {crawl_stats['total_tender_rows_parsed']}")
    print(f"  unique tender references found: {len(unique_refs)}")
    print(f"  counts by section_status: {crawl_stats['counts_by_section_status']}")
    print(f"  tenders missing detail_url (parsed): {crawl_stats['missing_detail_url_count']}")


def cmd_sync_details(db: TenderDB, section: str | None, limit: int | None, headless: bool):
    validate_required_profile(settings)
    tenders = db.get_tenders_for_detail_scrape(section=section, limit=limit)
    print(f"Processing {len(tenders)} tenders")

    scraper = DetailScraper(
        str(AUTH_FILE),
        COMPANY_EMAIL,
        company_name=COMPANY_NAME,
        contact_person=CONTACT_PERSON,
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=150)
        context = browser.new_context(storage_state=str(AUTH_FILE), accept_downloads=True)

        for row in tenders:
            print(f"\nOpening {row['reference']} | {row['section_status']}")
            result = scraper.scrape_one(context, row)

            if not result["ok"]:
                print("  failed to open")
                continue

            db.update_detail_results(
                tender_id=row["id"],
                current_url=result["current_url"],
                pdf_path=result["pdf_path"],
                text_path=result["text_path"],
                has_award_info=bool(result["award"]),
            )
            db.replace_vendor_registrations(row["id"], result["vendors"])

            if result["award"]:
                db.upsert_award_info(row["id"], row["reference"], result["award"])
                db.upsert_tender(
                    {
                        "reference": row["reference"],
                        "detail_url": row["detail_url"],
                        "section_status": "awarded",
                    }
                )

            print(f"  current_url: {result['current_url']}")
            print(f"  vendors: {len(result['vendors'])}")
            print(f"  pdf: {result['pdf_path'] or '-'}")
            print(f"  text: {result['text_path'] or '-'}")
            print(f"  award: {'yes' if result['award'] else 'no'}")

            time.sleep(1.25)

        browser.close()


def cmd_export(db: TenderDB):
    db.export_csvs()
    print("Exported:")
    for p in [
        EXPORT_DIR / "tenders_open.csv",
        EXPORT_DIR / "tenders_unawarded.csv",
        EXPORT_DIR / "tenders_awarded.csv",
        EXPORT_DIR / "award_info.csv",
        EXPORT_DIR / "vendor_registrations.csv",
    ]:
        print(f"  {p}")


def cmd_verify_export(db: TenderDB):
    master, summary = db.export_coverage()
    print("Exported coverage files:")
    print(f"  {master}")
    print(f"  {summary}")


def cmd_report(db: TenderDB):
    s = db.coverage_summary()
    print("Coverage report:")
    print(f"  total tenders in DB: {s['total_tenders']}")
    print(f"  total open tenders: {s['total_open']}")
    print(f"  total unawarded tenders: {s['total_unawarded']}")
    print(f"  total awarded tenders: {s['total_awarded']}")
    print(f"  total unknown tenders: {s['total_unknown']}")
    print(f"  with PDF paths: {s['with_pdf_path']}")
    print(f"  with extracted text: {s['with_extracted_text']}")
    print(f"  with award_info flag: {s['with_award_info']}")
    print(f"  award_info rows: {s['award_info_rows']}")
    print(f"  vendor registration rows: {s['vendor_registration_rows']}")
    print(f"  missing detail_url: {s['missing_detail_url']}")
    print(f"  missing pdf_path: {s['missing_pdf_path']}")
    print(f"  missing extracted_text_path: {s['missing_extracted_text_path']}")
    print(f"  awarded missing award_info: {s['awarded_missing_award_info']}")
    print(f"  counts by section_status: {s['counts_by_section_status']}")


def cmd_summary(db: TenderDB):
    cmd_report(db)


def build_parser():
    parser = argparse.ArgumentParser(description="Nunavut Tenders pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("sync-list")
    p_list.add_argument("--max-pages", type=int, default=220, help="Maximum pages to crawl for listing sync")
    p_list.add_argument("--seed-home-only", action="store_true", help="Only parse homepage and do not follow links")

    p_details = sub.add_parser("sync-details")
    p_details.add_argument("--section", choices=["open", "unawarded", "awarded", "unknown"], default=None)
    p_details.add_argument("--limit", type=int, default=20)
    p_details.add_argument("--headless", action="store_true")

    sub.add_parser("export")
    sub.add_parser("verify-export")
    sub.add_parser("summary")
    sub.add_parser("report")

    p_all = sub.add_parser("sync-all")
    p_all.add_argument("--section", choices=["open", "unawarded", "awarded", "unknown"], default=None)
    p_all.add_argument("--limit", type=int, default=20)
    p_all.add_argument("--headless", action="store_true")
    p_all.add_argument("--max-pages", type=int, default=220)
    p_all.add_argument("--seed-home-only", action="store_true")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    db = TenderDB(DB_PATH)
    try:
        if args.cmd == "sync-list":
            cmd_sync_list(db, max_pages=max(1, int(args.max_pages)), seed_home_only=bool(args.seed_home_only))
        elif args.cmd == "sync-details":
            cmd_sync_details(db, section=args.section, limit=args.limit, headless=args.headless)
        elif args.cmd == "export":
            cmd_export(db)
        elif args.cmd == "verify-export":
            cmd_verify_export(db)
        elif args.cmd == "summary":
            cmd_summary(db)
        elif args.cmd == "report":
            cmd_report(db)
        elif args.cmd == "sync-all":
            cmd_sync_list(db, max_pages=max(1, int(args.max_pages)), seed_home_only=bool(args.seed_home_only))
            cmd_sync_details(db, section=args.section, limit=args.limit, headless=args.headless)
            cmd_export(db)
            cmd_verify_export(db)
            cmd_report(db)
        else:
            parser.print_help()
            sys.exit(1)
    finally:
        db.close()


if __name__ == "__main__":
    main()
