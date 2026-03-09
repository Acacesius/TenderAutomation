#!/usr/bin/env python3
"""Bid assistance helpers for local tender workspace.

Rules-only mode is always available.
Optional LLM mode is enabled only when OPENAI_API_KEY is present and caller opts in.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from config import settings

DB_PATH = settings.db_path
OUTPUT_DIR = settings.bid_workspace_dir
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class BidContext:
    reference: str
    title: str
    section_status: str
    tender_type: str
    primary_category: str
    score: float
    decision: str
    location_fob: str
    issued_date: str
    closing_raw: str
    vendor_count: int
    reasoning: str
    matched_positive: str
    matched_negative: str
    disqualifiers: str
    detail_url: str
    pdf_path: str
    extracted_text_path: str
    award_value: str
    award_date: str
    award_vendor: str
    text: str


SECTION_ORDER = [
    "Opportunity Summary",
    "Likely Goods/Services Requested",
    "Delivery / Location Notes",
    "Likely Compliance Requirements",
    "Risks / Disqualifiers",
    "Competition Notes",
    "Suggested Supplier Search Terms",
    "Draft Bid Prep Checklist",
]


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _parse_pipe_list(value: str) -> list[str]:
    if not value:
        return []
    items = [norm(p) for p in str(value).split("|")]
    return [p for p in items if p]


def _extract_bullets(text: str, patterns: list[str], limit: int = 6) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    lowered = text.lower()
    for pat in patterns:
        if pat.lower() in lowered:
            found.append(pat)
        if len(found) >= limit:
            break
    return found


def _load_text(path: str) -> str:
    if not path:
        return ""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def load_bid_context(conn: sqlite3.Connection, reference: str) -> BidContext | None:
    row = conn.execute(
        """
        SELECT
            t.reference,
            COALESCE(t.description, t.reference, '') AS title,
            COALESCE(t.section_status, 'unknown') AS section_status,
            COALESCE(t.location_fob, '') AS location_fob,
            COALESCE(t.issued_date, '') AS issued_date,
            COALESCE(t.closing_raw, '') AS closing_raw,
            COALESCE(t.detail_url, '') AS detail_url,
            COALESCE(t.pdf_path, '') AS pdf_path,
            COALESCE(t.extracted_text_path, '') AS extracted_text_path,
            COALESCE(a.award_value, '') AS award_value,
            COALESCE(a.award_date, '') AS award_date,
            COALESCE(a.vendor_name, '') AS award_vendor,
            COALESCE(v.vendor_count, 0) AS vendor_count
        FROM tenders t
        LEFT JOIN award_info a ON a.tender_id = t.id
        LEFT JOIN (
            SELECT tender_id, COUNT(*) AS vendor_count
            FROM vendor_registrations
            GROUP BY tender_id
        ) v ON v.tender_id = t.id
        WHERE t.reference = ?
        """,
        (reference,),
    ).fetchone()

    if row is None:
        return None

    # Rank on demand for this single reference so workspace aligns with model output.
    import rank_tenders

    ranked_map = {
        r.reference: r
        for r in rank_tenders.rank_tenders(
            conn,
            section="open" if row["section_status"] == "open" else "all",
            include_no_text=True,
        )
    }
    ranked = ranked_map.get(reference)

    text = _load_text(row["extracted_text_path"])

    return BidContext(
        reference=row["reference"],
        title=row["title"],
        section_status=row["section_status"],
        tender_type=getattr(ranked, "tender_type", "unknown"),
        primary_category=getattr(ranked, "primary_category", "unknown"),
        score=float(getattr(ranked, "score", 0.0)),
        decision=getattr(ranked, "decision", "review"),
        location_fob=row["location_fob"],
        issued_date=row["issued_date"],
        closing_raw=row["closing_raw"],
        vendor_count=int(row["vendor_count"] or 0),
        reasoning=getattr(ranked, "reasoning", ""),
        matched_positive=getattr(ranked, "matched_positive", ""),
        matched_negative=getattr(ranked, "matched_negative", ""),
        disqualifiers=getattr(ranked, "disqualifiers", ""),
        detail_url=row["detail_url"],
        pdf_path=row["pdf_path"],
        extracted_text_path=row["extracted_text_path"],
        award_value=row["award_value"],
        award_date=row["award_date"],
        award_vendor=row["award_vendor"],
        text=text,
    )


def _rules_summary(ctx: BidContext) -> dict[str, list[str]]:
    text = (ctx.text or "")[:14000]
    lowered = text.lower()

    compliance_markers = [
        "mandatory",
        "bid bond",
        "performance bond",
        "insurance",
        "wscc",
        "workers compensation",
        "security clearance",
        "site visit",
        "deadline",
        "submission",
        "must",
    ]
    goods_markers = [
        "supply",
        "deliver",
        "equipment",
        "parts",
        "materials",
        "maintenance",
        "services",
        "construction",
        "installation",
        "training",
    ]

    goods_hits = _extract_bullets(lowered, goods_markers, limit=8)
    compliance_hits = _extract_bullets(lowered, compliance_markers, limit=8)
    disqualifiers = _parse_pipe_list(ctx.disqualifiers)
    negatives = _parse_pipe_list(ctx.matched_negative)
    positives = _parse_pipe_list(ctx.matched_positive)

    competition_notes: list[str] = []
    if ctx.vendor_count >= 50:
        competition_notes.append(f"High visible competition ({ctx.vendor_count} registered vendors).")
    elif ctx.vendor_count >= 20:
        competition_notes.append(f"Moderate competition ({ctx.vendor_count} registered vendors).")
    else:
        competition_notes.append(f"Current registered vendor count appears manageable ({ctx.vendor_count}).")

    if ctx.award_vendor:
        competition_notes.append(f"Past award vendor listed: {ctx.award_vendor}.")
    if ctx.award_value:
        competition_notes.append(f"Known award value indicator: {ctx.award_value}.")

    checklist = [
        "Read tender package and appendices end-to-end",
        "Extract all mandatory requirements into a compliance table",
        "Confirm product/service scope and exclusions",
        "Build pricing sheet with freight and FOB assumptions",
        "Gather required corporate/legal documents",
        "Assemble submission files and naming format",
        "Run final compliance check 24h before deadline",
    ]

    search_terms = [
        ctx.reference,
        ctx.title,
        ctx.primary_category,
        f"Nunavut {ctx.tender_type} supplier",
        "Arctic logistics supplier",
        "NNI NTI compliant vendor",
    ]

    return {
        "Opportunity Summary": [
            f"Reference: {ctx.reference}",
            f"Title: {ctx.title}",
            f"Status: {ctx.section_status}",
            f"Ranking: score {ctx.score:.0f}, decision {ctx.decision}",
            f"Category: {ctx.primary_category}, tender_type: {ctx.tender_type}",
            f"Closing: {ctx.closing_raw or 'not specified'}",
            f"Detail URL: {ctx.detail_url or 'not available'}",
        ],
        "Likely Goods/Services Requested": [
            f"Signals detected: {', '.join(goods_hits) if goods_hits else 'No strong keyword signal detected'}",
            f"Positive fit signals: {ctx.matched_positive or 'none'}",
        ],
        "Delivery / Location Notes": [
            f"Location/FOB: {ctx.location_fob or 'not specified'}",
            "Validate freight assumptions and delivery schedule for remote Nunavut routes.",
            "Confirm weather/season constraints and receiving windows if applicable.",
        ],
        "Likely Compliance Requirements": [
            f"Detected compliance markers: {', '.join(compliance_hits) if compliance_hits else 'No obvious markers in extracted text'}",
            "Confirm exact form templates, signature requirements, and submission method.",
            "Verify deadline timezone and upload/email protocol.",
        ],
        "Risks / Disqualifiers": [
            f"Disqualifiers from ranking: {ctx.disqualifiers or 'none detected'}",
            f"Negative category signals: {ctx.matched_negative or 'none detected'}",
            *([f"Risk: {d}" for d in disqualifiers[:5]] if disqualifiers else []),
            *([f"Watch item: {n}" for n in negatives[:4]] if negatives else []),
        ],
        "Competition Notes": competition_notes,
        "Suggested Supplier Search Terms": [s for s in search_terms if norm(s)],
        "Draft Bid Prep Checklist": checklist,
    }


def _llm_summary(ctx: BidContext, base_summary: dict[str, list[str]], model: str = "gpt-4o-mini") -> dict[str, list[str]]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        return base_summary

    try:
        from openai import OpenAI

        client = OpenAI(api_key=api_key)
        prompt = {
            "context": {
                "reference": ctx.reference,
                "title": ctx.title,
                "status": ctx.section_status,
                "score": ctx.score,
                "decision": ctx.decision,
                "location": ctx.location_fob,
                "vendor_count": ctx.vendor_count,
                "reasoning": ctx.reasoning,
                "matched_positive": ctx.matched_positive,
                "matched_negative": ctx.matched_negative,
                "disqualifiers": ctx.disqualifiers,
            },
            "instructions": (
                "Refine the bid prep summary. Return strict JSON object where each key is one of the requested "
                f"sections: {SECTION_ORDER}. Each value must be a short bullet list (array of strings)."
            ),
            "rules_based_summary": base_summary,
            "extracted_text_excerpt": (ctx.text or "")[:9000],
        }

        response = client.responses.create(
            model=model,
            input=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": json.dumps(prompt)}
                    ],
                }
            ],
            temperature=0.2,
        )
        text = response.output_text
        obj = json.loads(text)
        if isinstance(obj, dict) and all(key in obj for key in SECTION_ORDER):
            safe: dict[str, list[str]] = {}
            for key in SECTION_ORDER:
                val = obj.get(key, [])
                if isinstance(val, list):
                    safe[key] = [norm(str(x)) for x in val if norm(str(x))]
                else:
                    safe[key] = [norm(str(val))] if norm(str(val)) else []
            return safe
        return base_summary
    except Exception:
        return base_summary


def build_bid_summary(ctx: BidContext, allow_llm: bool = False) -> dict[str, list[str]]:
    rules = _rules_summary(ctx)
    if allow_llm and os.getenv("OPENAI_API_KEY", "").strip():
        return _llm_summary(ctx, rules)
    return rules


def summary_to_markdown(reference: str, sections: dict[str, list[str]]) -> str:
    lines = [f"# Bid Workspace Summary: {reference}", ""]
    for section in SECTION_ORDER:
        lines.append(f"## {section}")
        bullets = sections.get(section, [])
        if bullets:
            for item in bullets:
                lines.append(f"- {item}")
        else:
            lines.append("- (none)")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def export_summary(reference: str, markdown_text: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "_", reference).strip("_") or "tender"
    out = OUTPUT_DIR / f"{safe_ref}_{stamp}.md"
    out.write_text(markdown_text, encoding="utf-8")
    return out


def generate_bid_workspace(
    reference: str,
    db_path: str = str(DB_PATH),
    allow_llm: bool = False,
) -> dict[str, Any] | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ctx = load_bid_context(conn, reference)
        if ctx is None:
            return None

        sections = build_bid_summary(ctx, allow_llm=allow_llm)
        markdown = summary_to_markdown(ctx.reference, sections)
        return {
            "context": ctx,
            "sections": sections,
            "markdown": markdown,
        }
    finally:
        conn.close()
