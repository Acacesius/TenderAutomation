#!/usr/bin/env python3
"""
Tender scraper MVP

What this does
- Polls one or more tender listing pages
- Extracts listing cards using CSS selectors from a config object
- Normalizes the results
- Stores them in SQLite
- Detects new and changed tenders
- Optionally downloads attachment links it finds on detail pages

Why this shape
- Easy to run on a Surface laptop
- Minimal dependencies
- Good base before adding Playwright, PDFs, LLM parsing, or OpenClaw orchestration

Install
    python -m venv .venv
    source .venv/bin/activate  # Linux/macOS
    # .venv\Scripts\activate   # Windows PowerShell
    pip install requests beautifulsoup4 lxml

Run
    python tender_scraper.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from config import settings

DATA_DIR = settings.data_dir
ATTACHMENTS_DIR = DATA_DIR / "attachments"
DB_PATH = settings.db_path

DATA_DIR.mkdir(parents=True, exist_ok=True)
ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 30
POLL_SECONDS = 60 * 30


SITE_CONFIGS = [
    {
        "site_name": "nunavut_tenders",
        "list_url": "https://www.nunavuttenders.ca/",
        "listing_selector": "a[href*='Default.aspx?op=lnk&ref=']",
        "detail_attachment_selector": None,
        "detail_body_selector": "body",
    },
]


@dataclass
class TenderRecord:
    site_name: str
    source_list_url: str
    reference: str
    title: str
    detail_url: str
    closing_date_raw: str
    location: str
    description: str
    detail_text: str
    attachments_json: str
    content_hash: str
    first_seen_utc: str
    last_seen_utc: str


class TenderDB:
    def __init__(self, db_path: Path):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tenders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_name TEXT NOT NULL,
                source_list_url TEXT NOT NULL,
                reference TEXT,
                title TEXT NOT NULL,
                detail_url TEXT NOT NULL,
                closing_date_raw TEXT,
                location TEXT,
                description TEXT,
                detail_text TEXT,
                attachments_json TEXT,
                content_hash TEXT NOT NULL,
                first_seen_utc TEXT NOT NULL,
                last_seen_utc TEXT NOT NULL,
                UNIQUE(site_name, detail_url)
            );

            CREATE TABLE IF NOT EXISTS tender_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tender_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                event_utc TEXT NOT NULL,
                old_hash TEXT,
                new_hash TEXT,
                notes TEXT,
                FOREIGN KEY(tender_id) REFERENCES tenders(id)
            );
            """
        )
        self.conn.commit()

    def get_existing(self, site_name: str, detail_url: str) -> Optional[sqlite3.Row]:
        cur = self.conn.execute(
            "SELECT * FROM tenders WHERE site_name = ? AND detail_url = ?",
            (site_name, detail_url),
        )
        return cur.fetchone()

    def upsert_tender(self, record: TenderRecord) -> tuple[str, int]:
        existing = self.get_existing(record.site_name, record.detail_url)
        if existing is None:
            cur = self.conn.execute(
                """
                INSERT INTO tenders (
                    site_name, source_list_url, reference, title, detail_url,
                    closing_date_raw, location, description, detail_text,
                    attachments_json, content_hash, first_seen_utc, last_seen_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.site_name,
                    record.source_list_url,
                    record.reference,
                    record.title,
                    record.detail_url,
                    record.closing_date_raw,
                    record.location,
                    record.description,
                    record.detail_text,
                    record.attachments_json,
                    record.content_hash,
                    record.first_seen_utc,
                    record.last_seen_utc,
                ),
            )
            tender_id = cur.lastrowid
            self._add_event(tender_id, "new", None, record.content_hash, "New tender discovered")
            self.conn.commit()
            return "new", tender_id

        if existing["content_hash"] != record.content_hash:
            self.conn.execute(
                """
                UPDATE tenders
                SET reference = ?, title = ?, closing_date_raw = ?, location = ?,
                    description = ?, detail_text = ?, attachments_json = ?,
                    content_hash = ?, last_seen_utc = ?
                WHERE id = ?
                """,
                (
                    record.reference,
                    record.title,
                    record.closing_date_raw,
                    record.location,
                    record.description,
                    record.detail_text,
                    record.attachments_json,
                    record.content_hash,
                    record.last_seen_utc,
                    existing["id"],
                ),
            )
            self._add_event(existing["id"], "changed", existing["content_hash"], record.content_hash, "Tender changed")
            self.conn.commit()
            return "changed", int(existing["id"])

        self.conn.execute(
            "UPDATE tenders SET last_seen_utc = ? WHERE id = ?",
            (record.last_seen_utc, existing["id"]),
        )
        self.conn.commit()
        return "unchanged", int(existing["id"])

    def _add_event(
        self,
        tender_id: int,
        event_type: str,
        old_hash: Optional[str],
        new_hash: Optional[str],
        notes: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO tender_events (tender_id, event_type, event_utc, old_hash, new_hash, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tender_id, event_type, utc_now(), old_hash, new_hash, notes),
        )


class TenderScraper:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.db = TenderDB(DB_PATH)

    def run_once(self) -> None:
        total = 0
        for cfg in SITE_CONFIGS:
            try:
                tenders = list(self.scrape_listing_page(cfg))
                total += len(tenders)
                print(f"[{cfg['site_name']}] found {len(tenders)} listing(s)")
                for tender in tenders:
                    state, tender_id = self.db.upsert_tender(tender)
                    print(f"  - {state.upper():9} {tender.reference or '-'} | {tender.title} | id={tender_id}")
            except Exception as exc:
                print(f"[{cfg['site_name']}] ERROR: {exc}")
        print(f"Done. Processed {total} listing(s).")

    def scrape_listing_page(self, cfg: dict) -> Iterable[TenderRecord]:
        if cfg["site_name"] == "nunavut_tenders":
            yield from self.scrape_nunavut_tenders(cfg)
            return

        html = self.fetch_text(cfg["list_url"])
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select(cfg["listing_selector"])

        for card in cards:
            title = extract_text(card, cfg.get("title_selector"))
            detail_url = extract_href(card, cfg.get("detail_link_selector"), cfg["list_url"])
            reference = extract_text(card, cfg.get("reference_selector"))
            closing_date_raw = extract_text(card, cfg.get("closing_date_selector"))
            location = extract_text(card, cfg.get("location_selector"))
            description = extract_text(card, cfg.get("description_selector"))

            if not title or not detail_url:
                continue

            detail_text = ""
            attachments: list[str] = []
            try:
                detail_html = self.fetch_text(detail_url)
                detail_soup = BeautifulSoup(detail_html, "lxml")
                detail_text = extract_text(detail_soup, cfg.get("detail_body_selector"))
                attachments = self.extract_attachments(detail_soup, detail_url, cfg.get("detail_attachment_selector"))
                self.download_attachments(cfg["site_name"], reference or slugify(title), attachments)
            except Exception as exc:
                detail_text = f"DETAIL_FETCH_ERROR: {exc}"

            now = utc_now()
            payload = {
                "site_name": cfg["site_name"],
                "source_list_url": cfg["list_url"],
                "reference": reference,
                "title": title,
                "detail_url": detail_url,
                "closing_date_raw": closing_date_raw,
                "location": location,
                "description": description,
                "detail_text": detail_text,
                "attachments": attachments,
            }
            content_hash = stable_hash(payload)

            yield TenderRecord(
                site_name=cfg["site_name"],
                source_list_url=cfg["list_url"],
                reference=reference,
                title=title,
                detail_url=detail_url,
                closing_date_raw=closing_date_raw,
                location=location,
                description=description,
                detail_text=detail_text,
                attachments_json=json.dumps(attachments, ensure_ascii=False),
                content_hash=content_hash,
                first_seen_utc=now,
                last_seen_utc=now,
            )

    def scrape_nunavut_tenders(self, cfg: dict) -> Iterable[TenderRecord]:
        html = self.fetch_text(cfg["list_url"])
        soup = BeautifulSoup(html, "lxml")
        page_text = soup.get_text("\n", strip=True)

        seen_refs: set[str] = set()
        for a in soup.select("a[href*='Default.aspx?op=lnk&ref=']"):
            ref = normalize_whitespace(a.get_text(" ", strip=True))
            if not ref or ref in seen_refs:
                continue
            seen_refs.add(ref)

            detail_url = urljoin(cfg["list_url"], a.get("href", ""))
            line = find_line_for_reference(page_text, ref)
            parsed = parse_nunavut_listing_line(line, ref)

            description = parsed.get("description", "")
            location = parsed.get("location", "")
            issued_date = parsed.get("issued_date", "")
            closing_date_raw = parsed.get("closing_date", "")
            contact = parsed.get("contact", "")
            email = parsed.get("email", "")
            phone = parsed.get("phone", "")

            detail_text = (
                f"Registration gate page for {ref}. "
                f"Issued: {issued_date}. Closing: {closing_date_raw}. "
                f"Location: {location}. Contact: {contact}. "
                f"Phone: {phone}. Email: {email}."
            ).strip()

            payload = {
                "site_name": cfg["site_name"],
                "source_list_url": cfg["list_url"],
                "reference": ref,
                "title": description or ref,
                "detail_url": detail_url,
                "closing_date_raw": closing_date_raw,
                "location": location,
                "description": description,
                "detail_text": detail_text,
                "attachments": [],
            }
            now = utc_now()

            yield TenderRecord(
                site_name=cfg["site_name"],
                source_list_url=cfg["list_url"],
                reference=ref,
                title=description or ref,
                detail_url=detail_url,
                closing_date_raw=closing_date_raw,
                location=location,
                description=description,
                detail_text=detail_text,
                attachments_json="[]",
                content_hash=stable_hash(payload),
                first_seen_utc=now,
                last_seen_utc=now,
            )

    def fetch_text(self, url: str) -> str:
        resp = self.session.get(url, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        return resp.text

    def extract_attachments(self, soup: BeautifulSoup, base_url: str, selector: Optional[str]) -> list[str]:
        if not selector:
            return []
        urls: list[str] = []
        for a in soup.select(selector):
            href = a.get("href")
            if not href:
                continue
            full = urljoin(base_url, href)
            if full not in urls:
                urls.append(full)
        return urls

    def download_attachments(self, site_name: str, reference: str, urls: list[str]) -> None:
        if not urls:
            return
        target_dir = ATTACHMENTS_DIR / slugify(site_name) / slugify(reference)
        target_dir.mkdir(parents=True, exist_ok=True)

        for url in urls:
            try:
                filename = safe_filename_from_url(url)
                filepath = target_dir / filename
                if filepath.exists():
                    continue
                with self.session.get(url, timeout=HTTP_TIMEOUT, stream=True) as resp:
                    resp.raise_for_status()
                    with open(filepath, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
            except Exception as exc:
                print(f"    attachment download failed: {url} | {exc}")


# ---------- helpers ----------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()



def stable_hash(payload: dict) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()



def extract_text(node: BeautifulSoup, selector: Optional[str]) -> str:
    if not selector:
        return ""
    found = node.select_one(selector)
    if not found:
        return ""
    return normalize_whitespace(found.get_text(" ", strip=True))



def extract_href(node: BeautifulSoup, selector: Optional[str], base_url: str) -> str:
    if not selector:
        return ""
    found = node.select_one(selector)
    if not found:
        return ""
    href = found.get("href")
    if not href:
        return ""
    return urljoin(base_url, href)



def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()



def slugify(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = re.sub(r"-+", "-", value)
    return value.strip("-") or "item"



def safe_filename_from_url(url: str) -> str:
    path = urlparse(url).path
    name = os.path.basename(path) or "download.bin"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:180]



DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
CLOSING_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+ET\b")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"\b\d{3}-\d{3}-\d{4}\b")


KNOWN_LOCATIONS = [
    "Ottawa, ON",
    "Iqaluit, NU",
    "Nunavut",
    "Cambridge Bay, NU",
    "Grise Fiord, NU",
    "Kinngait, NU",
    "Gjoa Haven, NU",
    "Kugaaruk, NU",
    "Pangnirtung, NU",
    "Kimmirut, NU",
    "Sanikiluaq, NU",
    "Arctic Bay, NU",
    "Clyde River, NU",
    "Sanirajak, NU",
    "Igloolik, NU",
    "Pond Inlet, NU",
    "Qikiqtarjuaq, NU",
    "Resolute Bay, NU",
    "Taloyoak, NU",
    "Rankin Inlet, NU",
    "Arviat, NU",
    "Becancour, QC",
]


def find_line_for_reference(page_text: str, ref: str) -> str:
    for raw_line in page_text.splitlines():
        line = normalize_whitespace(raw_line)
        if line.startswith(ref):
            return line
    return ref


def parse_nunavut_listing_line(line: str, ref: str) -> dict:
    out = {
        "description": "",
        "location": "",
        "issued_date": "",
        "contact": "",
        "phone": "",
        "email": "",
        "closing_date": "",
    }

    working = line[len(ref):].strip() if line.startswith(ref) else line

    closing_match = CLOSING_RE.search(working)
    if closing_match:
        out["closing_date"] = closing_match.group(0)
        working = working.replace(closing_match.group(0), " ")

    email_match = EMAIL_RE.search(working)
    if email_match:
        out["email"] = email_match.group(0)
        working = working.replace(out["email"], " ")

    phone_match = PHONE_RE.search(working)
    if phone_match:
        out["phone"] = phone_match.group(0)
        working = working.replace(out["phone"], " ")

    dates = DATE_RE.findall(working)
    if dates:
        out["issued_date"] = dates[-1]
        working = working.replace(out["issued_date"], " ")

    for loc in sorted(KNOWN_LOCATIONS, key=len, reverse=True):
        if loc in working:
            out["location"] = loc
            working = working.replace(loc, " ")
            break

    cleaned = normalize_whitespace(working)
    if cleaned:
        parts = cleaned.rsplit(" ", 2)
        if len(parts) >= 2:
            out["contact"] = " ".join(parts[-2:])
            out["description"] = " ".join(parts[:-2]).strip()
        else:
            out["description"] = cleaned

    return out


def main() -> None:
    scraper = TenderScraper()

    run_forever = os.environ.get("RUN_FOREVER", "0") == "1"
    if not run_forever:
        scraper.run_once()
        return

    while True:
        started = time.time()
        print(f"\n=== scrape cycle start {utc_now()} ===")
        scraper.run_once()
        elapsed = int(time.time() - started)
        sleep_for = max(5, POLL_SECONDS - elapsed)
        print(f"Sleeping {sleep_for}s...")
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
