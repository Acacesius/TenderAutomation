#!/usr/bin/env python3
"""Rank Nunavut tenders by business viability.

Default ranking target is open tenders only.
Outputs:
- Timestamped CSV/JSON under data/ranking/
- data/ranking/latest_open_tenders.csv
- data/ranking/latest_open_tenders.json
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from config import settings

DB_PATH = settings.db_path
OUT_DIR = settings.ranking_dir
OUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_SCORE = 58

TENDER_TYPE_KEYWORDS = {
    "goods": [
        "supply",
        "supplies",
        "goods",
        "materials",
        "equipment",
        "parts",
        "replacement",
        "delivery",
        "procurement",
        "purchase",
        "consumable",
        "consumables",
        "furniture",
        "hardware",
        "filter",
        "filters",
        "tool",
        "tools",
    ],
    "services": [
        "services",
        "consulting",
        "advisory",
        "facilitation",
        "training",
        "inspection",
        "maintenance services",
        "janitorial services",
        "support services",
    ],
    "construction": [
        "construction",
        "renovation",
        "rehabilitation",
        "tenant improvement",
        "fit-up",
        "civil works",
        "contractor",
        "building",
        "roadwork",
    ],
}

TYPE_SCORE_ADJUSTMENTS = {
    "goods": 14,
    "mixed": 8,
    "services": -4,
    "construction": -6,
    "unknown": 0,
}

POSITIVE_CATEGORIES = {
    "office_supplies": {
        "keywords": [
            "office supplies",
            "stationery",
            "printer paper",
            "copy paper",
            "binders",
            "folders",
            "desk supplies",
        ],
        "weight": 9,
    },
    "print_consumables": {
        "keywords": ["toner", "ink", "cartridge", "drum unit", "printer supplies"],
        "weight": 9,
    },
    "office_furniture": {
        "keywords": ["furniture", "desk", "chair", "cabinet", "workstation", "shelving"],
        "weight": 7,
    },
    "it_hardware": {
        "keywords": [
            "laptop",
            "desktop",
            "monitor",
            "server",
            "network switch",
            "computer equipment",
            "it equipment",
            "peripheral",
        ],
        "weight": 8,
    },
    "janitorial_hygiene": {
        "keywords": ["janitorial", "hygiene", "disinfectant", "soap", "paper towel", "toilet paper"],
        "weight": 7,
    },
    "filters_parts_tools": {
        "keywords": [
            "filter",
            "filters",
            "parts",
            "replacement parts",
            "tools",
            "tool",
            "mechanical parts",
            "electrical supplies",
        ],
        "weight": 7,
    },
    "water_environmental_goods": {
        "keywords": ["water", "filtration", "purifier", "treatment", "environmental"],
        "weight": 6,
    },
    "medical_consumables": {
        "keywords": ["medical supplies", "gloves", "mask", "clinical supplies", "bandage"],
        "weight": 6,
    },
}

NEGATIVE_CATEGORIES = {
    "aviation_logistics": {
        "keywords": [
            "aviation",
            "air charter",
            "aircraft",
            "sealift",
            "freight forwarding",
            "marine logistics",
            "cargo handling",
            "transport canada",
            "air operator certificate",
            "aoc",
        ],
        "weight": 12,
    },
    "professional_services": {
        "keywords": [
            "consulting",
            "professional services",
            "engineering services",
            "legal services",
            "advisory",
            "facilitation",
            "therapy",
            "clinical supervision",
        ],
        "weight": 7,
    },
    "major_construction": {
        "keywords": [
            "major construction",
            "construction",
            "design-build",
            "rehabilitation",
            "terminal building",
            "runway",
            "tenant improvement",
        ],
        "weight": 8,
    },
    "labor_heavy_services": {
        "keywords": [
            "standing offer",
            "as and when",
            "as-needed",
            "snow removal",
            "janitorial services",
            "staff augmentation",
            "installation services",
        ],
        "weight": 6,
    },
}

DISQUALIFIER_PATTERNS = [
    (r"\bair operator certificate\b|\baoc\b", "AOC / air operator certificate"),
    (r"\btransport canada\b", "Transport Canada requirement"),
    (r"\bprofessional engineer\b|\bp\.?eng\b|engineering credentials", "Engineering credential requirement"),
    (r"\bbid bond\b|\bperformance bond\b|\bconsent of surety\b", "Bid/performance bond requirement"),
    (r"\bsecurity clearance\b", "Security clearance requirement"),
    (r"\bmandatory site visit\b|\bsite visit is mandatory\b", "Mandatory site visit"),
    (r"\bprior project experience\b|\bsimilar project(s)? experience\b|\bminimum .* years experience\b", "Prior project experience requirement"),
    (r"\bmanufacturer authorization\b|\bmanufacturer authorized\b", "Manufacturer authorization requirement"),
]

NUNAVUT_LOCATION_HINTS = [
    "iqaluit",
    "rankin inlet",
    "cambridge bay",
    "pangnirtung",
    "arviat",
    "kugluktuk",
    "kimmirut",
    "sanikiluaq",
    "grise fiord",
    "gjoa haven",
    "taloyoak",
    "pond inlet",
    "igloolik",
    "kinngait",
    "nunavut",
]


@dataclass
class RankedTender:
    tender_id: int
    reference: str
    section_status: str
    title: str
    tender_type: str
    primary_category: str
    score: int
    fit_score: int
    risk_score: int
    competition_penalty: int
    disqualifier_penalty: int
    decision: str
    closing_raw: str
    location_fob: str
    vendor_count: int
    matched_positive: str
    matched_negative: str
    disqualifiers: str
    reasoning: str
    detail_url: str
    pdf_path: str
    extracted_text_path: str


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def load_text(path: str | None) -> str:
    if not path:
        return ""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def classify_tender_type(title: str, text: str) -> str:
    blob = norm(f"{title}\n{text}")
    counts = {ttype: sum(1 for word in words if word in blob) for ttype, words in TENDER_TYPE_KEYWORDS.items()}

    goods = counts["goods"]
    services = counts["services"]
    construction = counts["construction"]

    if goods == 0 and services == 0 and construction == 0:
        return "unknown"

    if construction >= max(goods, services) and construction >= 2:
        return "construction"

    if goods > 0 and services > 0:
        if abs(goods - services) <= 1:
            return "mixed"
        return "goods" if goods > services else "services"

    if goods > 0:
        return "goods"
    if services > 0:
        return "services"
    return "unknown"


def collect_category_hits(blob: str, categories: dict) -> list[dict]:
    hits: list[dict] = []
    for label, meta in categories.items():
        matched = [kw for kw in meta["keywords"] if kw in blob]
        if matched:
            hits.append({"label": label, "weight": int(meta["weight"]), "keywords": matched})
    return hits


def detect_disqualifiers(text: str) -> list[str]:
    found: list[str] = []
    for pattern, label in DISQUALIFIER_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            found.append(label)
    return found


def competition_penalty(vendor_count: int) -> int:
    if vendor_count >= 120:
        return 10
    if vendor_count >= 80:
        return 8
    if vendor_count >= 50:
        return 6
    if vendor_count >= 30:
        return 4
    if vendor_count >= 15:
        return 2
    return 0


def location_bonus(location_fob: str, title: str, text: str) -> int:
    blob = norm(f"{location_fob}\n{title}\n{text}")
    hits = sum(1 for hint in NUNAVUT_LOCATION_HINTS if hint in blob)
    if hits >= 4:
        return 4
    if hits >= 1:
        return 2
    return 0


def choose_primary_category(pos_hits: Iterable[dict], tender_type: str) -> str:
    hits = list(pos_hits)
    if not hits:
        return tender_type if tender_type in {"goods", "services", "construction", "mixed"} else "unknown"
    best = max(hits, key=lambda h: (h["weight"], len(h["keywords"])))
    return str(best["label"])


def summarize_hits(hits: list[dict]) -> str:
    if not hits:
        return ""
    parts = []
    for hit in hits:
        preview = ", ".join(hit["keywords"][:4])
        parts.append(f"{hit['label']}: {preview}")
    return " | ".join(parts)


def decision_from_score(score: int) -> str:
    if score >= 70:
        return "pursue"
    if score >= 50:
        return "review"
    return "ignore"


def rank_row(row: sqlite3.Row) -> RankedTender:
    title = row["description"] or row["reference"] or ""
    raw_text = load_text(row["extracted_text_path"])
    combined_blob = norm(f"{title}\n{raw_text}")

    tender_type = classify_tender_type(title, raw_text)
    type_adjust = TYPE_SCORE_ADJUSTMENTS[tender_type]

    pos_hits = collect_category_hits(combined_blob, POSITIVE_CATEGORIES)
    neg_hits = collect_category_hits(combined_blob, NEGATIVE_CATEGORIES)
    disqualifiers = detect_disqualifiers(raw_text)

    pos_total = sum(hit["weight"] for hit in pos_hits)
    neg_total = sum(hit["weight"] for hit in neg_hits)

    loc_bonus = location_bonus(row["location_fob"] or "", title, raw_text)

    vendor_count = int(row["vendor_count"] or 0)
    comp_pen = competition_penalty(vendor_count)

    dq_pen = min(len(disqualifiers) * 4, 16)

    score = BASE_SCORE
    score += type_adjust
    score += pos_total
    score -= neg_total
    score += loc_bonus
    score -= comp_pen
    score -= dq_pen

    # Keep scores from collapsing too aggressively while preserving risk ordering.
    if score < 12 and (pos_total > 0 or tender_type in {"goods", "mixed"}):
        score = 12
    score = max(0, min(100, score))

    fit_score = max(0, min(100, 52 + max(type_adjust, 0) + pos_total + loc_bonus))
    risk_score = max(0, min(100, 40 + max(-type_adjust, 0) + neg_total + comp_pen + dq_pen))

    primary_category = choose_primary_category(pos_hits, tender_type)
    decision = decision_from_score(score)

    reason_parts = [
        f"base={BASE_SCORE}",
        f"type={tender_type}({type_adjust:+d})",
        f"positive_total={pos_total:+d}",
        f"negative_total={-neg_total:+d}",
        f"location_bonus={loc_bonus:+d}",
        f"competition_penalty={-comp_pen:+d} (vendors={vendor_count})",
        f"disqualifier_penalty={-dq_pen:+d}",
    ]
    if disqualifiers:
        reason_parts.append("disqualifiers=" + "; ".join(disqualifiers[:6]))

    return RankedTender(
        tender_id=int(row["id"]),
        reference=row["reference"] or "",
        section_status=row["section_status"] or "unknown",
        title=title,
        tender_type=tender_type,
        primary_category=primary_category,
        score=int(score),
        fit_score=int(fit_score),
        risk_score=int(risk_score),
        competition_penalty=int(comp_pen),
        disqualifier_penalty=int(dq_pen),
        decision=decision,
        closing_raw=row["closing_raw"] or "",
        location_fob=row["location_fob"] or "",
        vendor_count=vendor_count,
        matched_positive=summarize_hits(pos_hits),
        matched_negative=summarize_hits(neg_hits),
        disqualifiers=" | ".join(disqualifiers),
        reasoning=" | ".join(reason_parts),
        detail_url=row["detail_url"] or "",
        pdf_path=row["pdf_path"] or "",
        extracted_text_path=row["extracted_text_path"] or "",
    )


def fetch_source_rows(conn: sqlite3.Connection, section: str, include_no_text: bool) -> list[sqlite3.Row]:
    where_clauses = []
    params: list[str] = []

    if section != "all":
        where_clauses.append("COALESCE(t.section_status, 'unknown') = ?")
        params.append(section)

    if not include_no_text:
        where_clauses.append("COALESCE(t.extracted_text_path, '') != ''")

    where_sql = ""
    if where_clauses:
        where_sql = "WHERE " + " AND ".join(where_clauses)

    query = f"""
        SELECT
            t.*,
            COALESCE(v.vendor_count, 0) AS vendor_count
        FROM tenders t
        LEFT JOIN (
            SELECT tender_id, COUNT(*) AS vendor_count
            FROM vendor_registrations
            GROUP BY tender_id
        ) v ON v.tender_id = t.id
        {where_sql}
        ORDER BY t.id DESC
    """
    return conn.execute(query, params).fetchall()


def rank_tenders(conn: sqlite3.Connection, section: str = "open", include_no_text: bool = False) -> list[RankedTender]:
    rows = fetch_source_rows(conn, section=section, include_no_text=include_no_text)
    ranked = [rank_row(row) for row in rows]
    ranked.sort(key=lambda r: (r.score, r.fit_score, -r.risk_score, -r.vendor_count), reverse=True)
    return ranked


def write_rankings(rows: list[RankedTender], stem: str) -> tuple[Path, Path]:
    csv_path = OUT_DIR / f"{stem}.csv"
    json_path = OUT_DIR / f"{stem}.json"

    fieldnames = list(RankedTender.__dataclass_fields__.keys())

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for item in rows:
            writer.writerow(asdict(item))

    json_path.write_text(
        json.dumps([asdict(item) for item in rows], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return csv_path, json_path


def copy_as_latest(src_csv: Path, src_json: Path, latest_csv: Path, latest_json: Path) -> None:
    latest_csv.write_text(src_csv.read_text(encoding="utf-8"), encoding="utf-8")
    latest_json.write_text(src_json.read_text(encoding="utf-8"), encoding="utf-8")


def print_top(rows: list[RankedTender], top_n: int) -> None:
    print("\nTop ranked tenders:\n")
    for row in rows[:top_n]:
        print(
            f"{row.score:>3} | {row.decision:<7} | {row.reference:<28} | "
            f"{row.tender_type:<12} | {row.primary_category:<24} | vendors={row.vendor_count}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rank Nunavut tenders")
    parser.add_argument(
        "--section",
        choices=["open", "unawarded", "awarded", "unknown", "all"],
        default="open",
        help="Tender section to rank (default: open)",
    )
    parser.add_argument("--top", type=int, default=20, help="Show top N rows in terminal")
    parser.add_argument(
        "--include-no-text",
        action="store_true",
        help="Include tenders that do not have extracted text files",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        ranked_selected = rank_tenders(conn, section=args.section, include_no_text=args.include_no_text)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        selected_stem = f"tender_rankings_{args.section}_{stamp}"
        selected_csv, selected_json = write_rankings(ranked_selected, selected_stem)

        latest_section_csv = OUT_DIR / f"latest_{args.section}_tenders.csv"
        latest_section_json = OUT_DIR / f"latest_{args.section}_tenders.json"
        copy_as_latest(selected_csv, selected_json, latest_section_csv, latest_section_json)

        if args.section == "open":
            open_csv, open_json = selected_csv, selected_json
        else:
            open_rows = rank_tenders(conn, section="open", include_no_text=args.include_no_text)
            open_stem = f"tender_rankings_open_{stamp}"
            open_csv, open_json = write_rankings(open_rows, open_stem)

        latest_open_csv = OUT_DIR / "latest_open_tenders.csv"
        latest_open_json = OUT_DIR / "latest_open_tenders.json"
        copy_as_latest(open_csv, open_json, latest_open_csv, latest_open_json)

        printed = set()
        for path in (
            selected_csv,
            selected_json,
            latest_section_csv,
            latest_section_json,
            latest_open_csv,
            latest_open_json,
        ):
            if path not in printed:
                print(f"Wrote {path}")
                printed.add(path)

        print_top(ranked_selected, max(1, args.top))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
