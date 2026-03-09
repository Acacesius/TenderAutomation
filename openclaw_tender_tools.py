#!/usr/bin/env python3
"""OpenClaw tool wrappers for the local Nunavut tender pipeline.

These wrappers are deterministic, local-first, and safe by default.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import bid_helper
from config import settings
import daily_tender_hunter
import rank_tenders
from nunavut_tenders_pipeline import TenderDB, cmd_export, cmd_sync_details, cmd_sync_list, cmd_verify_export

DB_PATH = settings.db_path
RANKING_DIR = settings.ranking_dir
LATEST_OPEN_CSV = RANKING_DIR / "latest_open_tenders.csv"
LATEST_OPEN_JSON = RANKING_DIR / "latest_open_tenders.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def refresh_tender_index(
    max_pages: int = 220,
    seed_home_only: bool = False,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    db = TenderDB(db_path)
    try:
        cmd_sync_list(db, max_pages=max(1, int(max_pages)), seed_home_only=bool(seed_home_only))
        cmd_verify_export(db)
        coverage = db.coverage_summary()
        return {
            "ok": True,
            "timestamp_utc": _utc_now(),
            "action": "refresh_tender_index",
            "max_pages": int(max_pages),
            "seed_home_only": bool(seed_home_only),
            "coverage": coverage,
        }
    finally:
        db.close()


def harvest_tender_details(
    section: str = "open",
    limit: int = 40,
    headless: bool = True,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    db = TenderDB(db_path)
    try:
        before = db.coverage_summary()
        cmd_sync_details(
            db,
            section=section if section in {"open", "unawarded", "awarded", "unknown"} else None,
            limit=max(1, int(limit)),
            headless=bool(headless),
        )
        cmd_export(db)
        after = db.coverage_summary()
        return {
            "ok": True,
            "timestamp_utc": _utc_now(),
            "action": "harvest_tender_details",
            "section": section,
            "limit": int(limit),
            "headless": bool(headless),
            "before": before,
            "after": after,
            "delta_pdf": int(after.get("with_pdf_path", 0) - before.get("with_pdf_path", 0)),
            "delta_text": int(after.get("with_extracted_text", 0) - before.get("with_extracted_text", 0)),
            "delta_vendor_rows": int(after.get("vendor_registration_rows", 0) - before.get("vendor_registration_rows", 0)),
        }
    finally:
        db.close()


def rank_open_tenders(
    top_n: int = 20,
    include_no_text: bool = True,
    persist_latest: bool = True,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        ranked = rank_tenders.rank_tenders(conn, section="open", include_no_text=bool(include_no_text))
    finally:
        conn.close()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"tender_rankings_open_{stamp}"
    csv_path, json_path = rank_tenders.write_rankings(ranked, stem)
    if persist_latest:
        rank_tenders.copy_as_latest(csv_path, json_path, LATEST_OPEN_CSV, LATEST_OPEN_JSON)

    top_payload = [asdict(r) for r in ranked[: max(1, int(top_n))]]
    return {
        "ok": True,
        "timestamp_utc": _utc_now(),
        "action": "rank_open_tenders",
        "count_ranked": int(len(ranked)),
        "top_n": int(top_n),
        "top": top_payload,
        "paths": {
            "ranking_csv": str(csv_path),
            "ranking_json": str(json_path),
            "latest_ranking_csv": str(LATEST_OPEN_CSV),
            "latest_ranking_json": str(LATEST_OPEN_JSON),
        },
    }


def get_top_open_tenders(
    top_n: int = 10,
    min_score: int = 0,
    decision: str | None = None,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        ranked = rank_tenders.rank_tenders(conn, section="open", include_no_text=True)
    finally:
        conn.close()

    filtered = []
    for row in ranked:
        if int(row.score) < int(min_score):
            continue
        if decision and row.decision != decision:
            continue
        filtered.append(asdict(row))

    return {
        "ok": True,
        "timestamp_utc": _utc_now(),
        "action": "get_top_open_tenders",
        "total_candidates": int(len(filtered)),
        "top_n": int(top_n),
        "rows": filtered[: max(1, int(top_n))],
    }


def get_tender_detail(reference: str, db_path: str = str(DB_PATH)) -> dict[str, Any]:
    ref = str(reference or "").strip()
    if not ref:
        return {"ok": False, "error": "reference is required"}

    conn = _connect(db_path)
    try:
        tender = conn.execute(
            """
            SELECT
                t.*,
                COALESCE(v.vendor_count, 0) AS vendor_count
            FROM tenders t
            LEFT JOIN (
                SELECT tender_id, COUNT(*) AS vendor_count
                FROM vendor_registrations
                GROUP BY tender_id
            ) v ON v.tender_id = t.id
            WHERE LOWER(TRIM(COALESCE(t.reference,''))) = LOWER(TRIM(?))
            LIMIT 1
            """,
            (ref,),
        ).fetchone()

        if tender is None:
            return {"ok": False, "error": f"tender not found: {ref}"}

        tender_id = int(tender["id"])
        vendors = conn.execute(
            """
            SELECT vendor_name, email_address, contact_person, phone_number, scraped_utc
            FROM vendor_registrations
            WHERE tender_id = ?
            ORDER BY id DESC
            """,
            (tender_id,),
        ).fetchall()
        awards = conn.execute(
            """
            SELECT *
            FROM award_info
            WHERE tender_id = ?
            ORDER BY id DESC
            """,
            (tender_id,),
        ).fetchall()

        ranked_rows = rank_tenders.rank_tenders(conn, section="all", include_no_text=True)
        ranked_map = {r.reference: r for r in ranked_rows}
        ranked = ranked_map.get(tender["reference"])

        return {
            "ok": True,
            "timestamp_utc": _utc_now(),
            "action": "get_tender_detail",
            "reference": tender["reference"],
            "tender": {k: tender[k] for k in tender.keys()},
            "ranking": asdict(ranked) if ranked else {},
            "vendor_count": int(tender["vendor_count"] or 0),
            "vendors": [{k: row[k] for k in row.keys()} for row in vendors],
            "award_info": [{k: row[k] for k in row.keys()} for row in awards],
        }
    finally:
        conn.close()


def generate_bid_workspace_summary(
    reference: str,
    allow_llm: bool = False,
    llm_approved: bool = False,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    if allow_llm and not llm_approved:
        return {
            "ok": False,
            "error": (
                "LLM bid summary requested without approval. "
                "Set llm_approved=True after explicit user approval."
            ),
            "llm_used": False,
        }

    result = bid_helper.generate_bid_workspace(
        reference=str(reference or "").strip(),
        db_path=db_path,
        allow_llm=bool(allow_llm),
    )
    if not result:
        return {"ok": False, "error": f"unable to build bid summary for {reference}"}

    out_path = bid_helper.export_summary(reference, result["markdown"])
    return {
        "ok": True,
        "timestamp_utc": _utc_now(),
        "action": "generate_bid_workspace_summary",
        "reference": reference,
        "summary_path": str(out_path),
        "sections": result["sections"],
        "llm_used": bool(allow_llm),
    }


def generate_daily_digest(
    top: int = 10,
    detail_limit_open: int = 40,
    detail_limit_unawarded: int = 20,
    detail_limit_awarded: int = 10,
    with_bid_summaries: bool = False,
    allow_llm_for_bid_summaries: bool = False,
    llm_approved: bool = False,
    send_email: bool = False,
    email_approved: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if send_email and not email_approved:
        return {
            "ok": False,
            "error": (
                "email delivery requested without approval. "
                "Set email_approved=True after explicit user approval."
            ),
            "email_sent": False,
        }
    if allow_llm_for_bid_summaries and not llm_approved:
        return {
            "ok": False,
            "error": (
                "LLM bid summaries requested without approval. "
                "Set llm_approved=True after explicit user approval."
            ),
            "email_sent": False,
        }

    return daily_tender_hunter.run_daily_hunter(
        top=int(top),
        detail_limit_open=int(detail_limit_open),
        detail_limit_unawarded=int(detail_limit_unawarded),
        detail_limit_awarded=int(detail_limit_awarded),
        with_bid_summaries=bool(with_bid_summaries),
        allow_llm_for_bid_summaries=bool(allow_llm_for_bid_summaries and llm_approved),
        email=bool(send_email),
        dry_run=bool(dry_run),
    )


def inspect_tender(
    reference: str,
    include_bid_helper: bool = True,
    allow_llm: bool = False,
    db_path: str = str(DB_PATH),
) -> dict[str, Any]:
    detail = get_tender_detail(reference, db_path=db_path)
    if not detail.get("ok"):
        return detail

    tender = detail["tender"]
    text_path = str(tender.get("extracted_text_path", "") or "").strip()
    extracted_text = ""
    if text_path:
        p = Path(text_path)
        if p.exists() and p.is_file():
            extracted_text = p.read_text(encoding="utf-8", errors="ignore")

    bid = None
    if include_bid_helper:
        bid = bid_helper.generate_bid_workspace(
            reference=reference,
            db_path=db_path,
            allow_llm=bool(allow_llm),
        )

    structured = {
        "reference": detail["reference"],
        "status": tender.get("section_status", "unknown"),
        "title": tender.get("description", "") or tender.get("reference", ""),
        "vendor_count": detail.get("vendor_count", 0),
        "has_award_info": bool(detail.get("award_info")),
        "pdf_path": tender.get("pdf_path", ""),
        "extracted_text_path": tender.get("extracted_text_path", ""),
        "ranking": detail.get("ranking", {}),
        "award_info": detail.get("award_info", []),
        "text_preview": extracted_text[:6000],
    }
    if bid:
        structured["bid_helper_sections"] = bid.get("sections", {})

    return {
        "ok": True,
        "timestamp_utc": _utc_now(),
        "action": "inspect_tender",
        "summary": structured,
    }


def refresh_and_rank(
    max_pages: int = 220,
    detail_limit_open: int = 40,
    top_n: int = 15,
    headless: bool = True,
) -> dict[str, Any]:
    refreshed = refresh_tender_index(max_pages=max_pages, seed_home_only=False)
    harvested = harvest_tender_details(section="open", limit=detail_limit_open, headless=headless)
    ranked = rank_open_tenders(top_n=top_n, include_no_text=True, persist_latest=True)
    return {
        "ok": all([refreshed.get("ok"), harvested.get("ok"), ranked.get("ok")]),
        "timestamp_utc": _utc_now(),
        "action": "refresh_and_rank",
        "refresh": refreshed,
        "harvest": harvested,
        "rank": ranked,
    }


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


__all__ = [
    "refresh_tender_index",
    "harvest_tender_details",
    "rank_open_tenders",
    "get_top_open_tenders",
    "get_tender_detail",
    "generate_bid_workspace_summary",
    "generate_daily_digest",
    "inspect_tender",
    "refresh_and_rank",
    "to_json",
]
