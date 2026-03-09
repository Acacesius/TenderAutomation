#!/usr/bin/env python3
"""Fully automated morning tender hunter workflow for local Ubuntu use."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import smtplib
import sqlite3
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import bid_helper
import rank_tenders
from config import settings, smtp_ready
from nunavut_tenders_pipeline import (
    TenderDB,
    cmd_export,
    cmd_sync_details,
    cmd_sync_list,
    cmd_verify_export,
)

DB_PATH = settings.db_path
LOG_DIR = settings.logs_dir
DIGEST_DIR = settings.daily_digest_dir
RANKING_DIR = settings.ranking_dir

DEFAULT_TOP = 10
DEFAULT_DETAIL_LIMIT_OPEN = 40
DEFAULT_DETAIL_LIMIT_UNAWARDED = 20
DEFAULT_DETAIL_LIMIT_AWARDED = 10
REVIEW_SCORE_THRESHOLD = 60

class _LogWriter:
    def __init__(self, logger: logging.Logger, level: int) -> None:
        self.logger = logger
        self.level = level

    def write(self, message: str) -> int:
        text = message.strip()
        if text:
            self.logger.log(self.level, text)
        return len(message)

    def flush(self) -> None:
        return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run daily morning tender hunter workflow")
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help="Top N opportunities to include in digest")
    parser.add_argument("--detail-limit-open", type=int, default=DEFAULT_DETAIL_LIMIT_OPEN)
    parser.add_argument("--detail-limit-unawarded", type=int, default=DEFAULT_DETAIL_LIMIT_UNAWARDED)
    parser.add_argument("--detail-limit-awarded", type=int, default=DEFAULT_DETAIL_LIMIT_AWARDED)
    parser.add_argument("--with-bid-summaries", action="store_true", help="Generate bid prep summaries")
    parser.add_argument("--email", action="store_true", help="Send digest email when SMTP env is configured")
    parser.add_argument("--dry-run", action="store_true", help="Skip network scraping and email send")
    return parser.parse_args()


def setup_logging(stamp: str) -> tuple[logging.Logger, Path]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"daily_tender_hunter_{stamp}.log"

    logger = logging.getLogger("daily_hunter")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger, log_path


def run_step(logger: logging.Logger, name: str, func, *args, **kwargs) -> Any:
    logger.info("[%s] start", name)
    out_writer = _LogWriter(logger, logging.INFO)
    err_writer = _LogWriter(logger, logging.ERROR)
    with redirect_stdout(out_writer), redirect_stderr(err_writer):
        result = func(*args, **kwargs)
    logger.info("[%s] done", name)
    return result


def copy_latest(src: Path, latest: Path) -> None:
    latest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, latest)


def smtp_config() -> tuple[bool, dict[str, str], list[str]]:
    ready, missing = smtp_ready(settings)
    values = {
        "TENDER_SMTP_HOST": settings.smtp_host,
        "TENDER_SMTP_PORT": str(settings.smtp_port),
        "TENDER_SMTP_USER": settings.smtp_user,
        "TENDER_SMTP_PASS": settings.smtp_pass,
        "TENDER_EMAIL_FROM": settings.email_from,
        "TENDER_EMAIL_TO": settings.email_to,
        "TENDER_SMTP_USE_SSL": "true" if settings.smtp_use_ssl else "false",
    }
    return ready, values, missing


def _path_exists(path_str: str) -> bool:
    if not path_str:
        return False
    p = Path(path_str)
    return p.exists() and p.is_file()


def build_market_notes(
    conn: sqlite3.Connection,
    top_rows: list[rank_tenders.RankedTender],
) -> list[str]:
    notes: list[str] = []

    high_comp = [r for r in top_rows if r.vendor_count >= 30]
    if high_comp:
        refs = ", ".join(r.reference for r in high_comp[:5])
        notes.append(f"Unusually high competition in {len(high_comp)} top tenders (>=30 vendors): {refs}.")
    else:
        notes.append("Competition in top tenders is currently moderate-to-low.")

    awarded_rows = rank_tenders.fetch_source_rows(conn, section="awarded", include_no_text=True)
    ranked_awarded = [rank_tenders.rank_row(row) for row in awarded_rows]
    counts: dict[str, int] = {}
    for row in ranked_awarded:
        category = row.primary_category or "unknown"
        counts[category] = counts.get(category, 0) + 1
    repeated = [f"{k} ({v})" for k, v in sorted(counts.items(), key=lambda x: x[1], reverse=True) if v >= 2]
    if repeated:
        notes.append("Categories showing repeated awards: " + ", ".join(repeated[:6]) + ".")

    missing_text = [r.reference for r in top_rows if not _path_exists(r.extracted_text_path)]
    if missing_text:
        notes.append("Top tenders missing extracted text: " + ", ".join(missing_text[:8]) + ".")

    return notes


def generate_bid_summaries(
    logger: logging.Logger,
    top_rows: list[rank_tenders.RankedTender],
    allow_llm: bool,
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for row in top_rows:
        result = bid_helper.generate_bid_workspace(
            reference=row.reference,
            db_path=str(DB_PATH),
            allow_llm=allow_llm,
        )
        if not result:
            logger.warning("bid summary skipped for %s", row.reference)
            continue

        markdown = result["markdown"]
        out_path = bid_helper.export_summary(row.reference, markdown)
        summaries.append(
            {
                "reference": row.reference,
                "path": str(out_path),
                "sections": result["sections"],
            }
        )
        logger.info("bid summary written: %s", out_path)
    return summaries


def render_digest_markdown(digest: dict[str, Any]) -> str:
    summary = digest["summary"]
    lines = [
        f"# Daily Tender Hunter Digest - {summary['generated_local']}",
        "",
        "## Snapshot",
        f"- Total open tenders: {summary['total_open']}",
        f"- Total unawarded tenders: {summary['total_unawarded']}",
        f"- Total awarded tenders: {summary['total_awarded']}",
        f"- PDFs available: {summary['pdf_count']}",
        f"- Extracted text files: {summary['text_count']}",
        "",
        "## Top Ranked Open Tenders",
    ]

    for idx, item in enumerate(digest["top_ranked_open_tenders"], start=1):
        lines.extend(
            [
                f"### {idx}. {item['reference']} ({item['score']})",
                f"- Decision: {item['decision']}",
                f"- Title: {item['title']}",
                f"- Category: {item['category']}",
                f"- Tender Type: {item['tender_type']}",
                f"- Vendor Count: {item['vendor_count']}",
                f"- PDF Path: {item['pdf_path'] or '(none)'}",
                f"- Extracted Text Path: {item['extracted_text_path'] or '(none)'}",
                f"- Reasoning: {item['reasoning']}",
                "",
            ]
        )

    lines.append("## High Priority Pursue")
    pursue = digest["high_priority_pursue"]
    if pursue:
        lines.extend([f"- {x['reference']} ({x['score']})" for x in pursue])
    else:
        lines.append("- None")

    lines.append("")
    lines.append(f"## Review Candidates (score >= {REVIEW_SCORE_THRESHOLD})")
    review = digest["review_candidates"]
    if review:
        lines.extend([f"- {x['reference']} ({x['score']})" for x in review])
    else:
        lines.append("- None")

    lines.extend(["", "## Market Notes"])
    notes = digest.get("market_notes", [])
    if notes:
        lines.extend([f"- {n}" for n in notes])
    else:
        lines.append("- None")

    bid_summaries = digest.get("bid_summaries", [])
    if bid_summaries:
        lines.extend(["", "## Bid Prep Summaries"])
        for item in bid_summaries:
            lines.append(f"- {item['reference']}: {item['path']}")

    return "\n".join(lines).strip() + "\n"


def write_digest_files(stamp: str, digest: dict[str, Any], markdown: str) -> tuple[Path, Path]:
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    md_path = DIGEST_DIR / f"digest_{stamp}.md"
    json_path = DIGEST_DIR / f"digest_{stamp}.json"
    latest_md = DIGEST_DIR / "latest_digest.md"
    latest_json = DIGEST_DIR / "latest_digest.json"

    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(json.dumps(digest, indent=2, ensure_ascii=False), encoding="utf-8")

    copy_latest(md_path, latest_md)
    copy_latest(json_path, latest_json)
    return md_path, json_path


def send_digest_email(
    logger: logging.Logger,
    smtp_values: dict[str, str],
    summary: dict[str, Any],
    top_rows: list[dict[str, Any]],
    markdown_path: Path,
    ranking_csv_path: Path | None,
) -> tuple[bool, str]:
    host = smtp_values["TENDER_SMTP_HOST"]
    port = int(smtp_values["TENDER_SMTP_PORT"])
    user = smtp_values["TENDER_SMTP_USER"]
    password = smtp_values["TENDER_SMTP_PASS"]
    mail_from = smtp_values["TENDER_EMAIL_FROM"]
    recipients = [x.strip() for x in smtp_values["TENDER_EMAIL_TO"].split(",") if x.strip()]

    msg = EmailMessage()
    msg["Subject"] = f"Nunavut Daily Tender Digest - {summary['generated_local']}"
    msg["From"] = mail_from
    msg["To"] = ", ".join(recipients)

    body_lines = [
        f"Generated: {summary['generated_local']}",
        f"Open: {summary['total_open']} | Unawarded: {summary['total_unawarded']} | Awarded: {summary['total_awarded']}",
        f"PDFs: {summary['pdf_count']} | Extracted text: {summary['text_count']}",
        "",
        "Top opportunities:",
    ]
    for item in top_rows[:5]:
        body_lines.append(f"- {item['reference']} | score={item['score']} | {item['decision']}")

    msg.set_content("\n".join(body_lines))

    md_bytes = markdown_path.read_bytes()
    msg.add_attachment(md_bytes, maintype="text", subtype="markdown", filename=markdown_path.name)

    if ranking_csv_path and ranking_csv_path.exists():
        msg.add_attachment(
            ranking_csv_path.read_bytes(),
            maintype="text",
            subtype="csv",
            filename=ranking_csv_path.name,
        )

    try:
        use_ssl = smtp_values.get("TENDER_SMTP_USE_SSL", "true").strip().lower() in {"1", "true", "yes", "on"}
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=25) as server:
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=25) as server:
                server.ehlo()
                try:
                    server.starttls()
                    server.ehlo()
                except Exception:
                    logger.warning("SMTP STARTTLS not available; attempting plain SMTP")
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        return True, "sent"
    except Exception as exc:
        return False, str(exc)


def run_daily_hunter(
    top: int = DEFAULT_TOP,
    detail_limit_open: int = DEFAULT_DETAIL_LIMIT_OPEN,
    detail_limit_unawarded: int = DEFAULT_DETAIL_LIMIT_UNAWARDED,
    detail_limit_awarded: int = DEFAULT_DETAIL_LIMIT_AWARDED,
    with_bid_summaries: bool = False,
    allow_llm_for_bid_summaries: bool | None = None,
    email: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    logger, log_path = setup_logging(stamp)

    logger.info("Daily tender hunter started")
    logger.info("log file: %s", log_path)
    logger.info(
        "flags | top=%s open=%s unawarded=%s awarded=%s with_bid_summaries=%s email=%s dry_run=%s",
        top,
        detail_limit_open,
        detail_limit_unawarded,
        detail_limit_awarded,
        with_bid_summaries,
        email,
        dry_run,
    )

    db = TenderDB(DB_PATH)
    digest_md_path: Path | None = None
    digest_json_path: Path | None = None
    latest_ranking_csv: Path | None = None
    email_sent = False
    email_status = "skipped"
    bid_summaries_created = 0

    try:
        if not dry_run:
            run_step(logger, "sync-list", cmd_sync_list, db, max_pages=220, seed_home_only=False)
            run_step(logger, "verify-export", cmd_verify_export, db)

            if detail_limit_open > 0:
                run_step(
                    logger,
                    "sync-details-open",
                    cmd_sync_details,
                    db,
                    section="open",
                    limit=detail_limit_open,
                    headless=True,
                )
            if detail_limit_unawarded > 0:
                run_step(
                    logger,
                    "sync-details-unawarded",
                    cmd_sync_details,
                    db,
                    section="unawarded",
                    limit=detail_limit_unawarded,
                    headless=True,
                )
            if detail_limit_awarded > 0:
                run_step(
                    logger,
                    "sync-details-awarded",
                    cmd_sync_details,
                    db,
                    section="awarded",
                    limit=detail_limit_awarded,
                    headless=True,
                )

            run_step(logger, "export", cmd_export, db)
            run_step(logger, "verify-export-post", cmd_verify_export, db)
        else:
            logger.info("dry-run enabled: skipping listing sync and detail harvesting")

        coverage = db.coverage_summary()

        ranked_open = rank_tenders.rank_tenders(db.conn, section="open", include_no_text=True)
        ranking_stem = f"tender_rankings_open_{stamp}"
        ranking_csv, ranking_json = rank_tenders.write_rankings(ranked_open, ranking_stem)
        latest_ranking_csv = RANKING_DIR / "latest_open_tenders.csv"
        latest_ranking_json = RANKING_DIR / "latest_open_tenders.json"
        rank_tenders.copy_as_latest(ranking_csv, ranking_json, latest_ranking_csv, latest_ranking_json)

        top_n = max(1, int(top))
        top_rows = ranked_open[:top_n]

        top_payload = [
            {
                "reference": r.reference,
                "score": r.score,
                "decision": r.decision,
                "title": r.title,
                "category": r.primary_category,
                "tender_type": r.tender_type,
                "vendor_count": r.vendor_count,
                "reasoning": r.reasoning,
                "pdf_path": r.pdf_path,
                "extracted_text_path": r.extracted_text_path,
            }
            for r in top_rows
        ]

        pursue = [x for x in top_payload if x["decision"] == "pursue"]
        review = [x for x in top_payload if x["decision"] == "review" and x["score"] >= REVIEW_SCORE_THRESHOLD]

        market_notes = build_market_notes(db.conn, top_rows)

        bid_summaries: list[dict[str, Any]] = []
        if with_bid_summaries and top_rows:
            if allow_llm_for_bid_summaries is None:
                allow_llm = bool(settings.openai_api_key.strip())
            else:
                allow_llm = bool(allow_llm_for_bid_summaries)
            bid_summaries = generate_bid_summaries(logger, top_rows, allow_llm=allow_llm)
            bid_summaries_created = len(bid_summaries)

        generated_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        digest = {
            "summary": {
                "generated_local": generated_local,
                "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "total_tenders": coverage["total_tenders"],
                "total_open": coverage["total_open"],
                "total_unawarded": coverage["total_unawarded"],
                "total_awarded": coverage["total_awarded"],
                "pdf_count": coverage["with_pdf_path"],
                "text_count": coverage["with_extracted_text"],
                "top_n": top_n,
                "rankings_based_on": "open_tenders_only",
            },
            "top_ranked_open_tenders": top_payload,
            "high_priority_pursue": pursue,
            "review_candidates": review,
            "market_notes": market_notes,
            "bid_summaries": bid_summaries,
            "paths": {
                "ranking_csv": str(ranking_csv),
                "ranking_json": str(ranking_json),
                "latest_ranking_csv": str(latest_ranking_csv),
                "latest_ranking_json": str(latest_ranking_json),
            },
        }

        markdown = render_digest_markdown(digest)
        digest_md_path, digest_json_path = write_digest_files(stamp, digest, markdown)

        if email and not dry_run:
            configured, smtp_values, missing = smtp_config()
            if configured:
                email_sent, status = send_digest_email(
                    logger=logger,
                    smtp_values=smtp_values,
                    summary=digest["summary"],
                    top_rows=top_payload,
                    markdown_path=digest_md_path,
                    ranking_csv_path=latest_ranking_csv,
                )
                email_status = status
                if email_sent:
                    logger.info("digest email sent")
                else:
                    logger.error("digest email failed: %s", status)
            else:
                email_status = f"missing SMTP env: {', '.join(missing)}"
                logger.info("email skipped: %s", email_status)
        elif email and dry_run:
            email_status = "dry-run"
            logger.info("email skipped in dry-run mode")

        missing_top_assets = [
            r.reference
            for r in top_rows
            if not _path_exists(r.pdf_path) or not _path_exists(r.extracted_text_path)
        ]

        print("\n[health-summary]")
        print(f"  total_tenders: {coverage['total_tenders']}")
        print(f"  open_tenders_ranked: {len(ranked_open)}")
        print(f"  digest_written_md: {digest_md_path}")
        print(f"  digest_written_json: {digest_json_path}")
        print(f"  email: {'sent' if email_sent else 'skipped'} ({email_status})")
        print(f"  bid_summaries_created: {bid_summaries_created}")
        print(
            "  top_tenders_missing_pdf_or_text: "
            + (", ".join(missing_top_assets) if missing_top_assets else "none")
        )

        logger.info("Daily tender hunter completed")
        return {
            "ok": True,
            "stamp": stamp,
            "total_tenders": int(coverage["total_tenders"]),
            "open_tenders_ranked": int(len(ranked_open)),
            "top_opportunities": top_payload,
            "digest_path": str(digest_json_path) if digest_json_path else "",
            "digest_markdown_path": str(digest_md_path) if digest_md_path else "",
            "bid_summary_paths": [str(item["path"]) for item in bid_summaries],
            "email_sent": bool(email_sent),
            "email_status": email_status,
            "ranking_csv_path": str(latest_ranking_csv) if latest_ranking_csv else "",
            "log_path": str(log_path),
        }
    except Exception as exc:
        logger.exception("Daily tender hunter failed: %s", exc)
        return {
            "ok": False,
            "stamp": stamp,
            "error": str(exc),
            "total_tenders": 0,
            "open_tenders_ranked": 0,
            "top_opportunities": [],
            "digest_path": str(digest_json_path) if digest_json_path else "",
            "digest_markdown_path": str(digest_md_path) if digest_md_path else "",
            "bid_summary_paths": [],
            "email_sent": False,
            "email_status": email_status,
            "ranking_csv_path": str(latest_ranking_csv) if latest_ranking_csv else "",
            "log_path": str(log_path),
        }
    finally:
        db.close()


def main() -> int:
    args = parse_args()
    result = run_daily_hunter(
        top=args.top,
        detail_limit_open=args.detail_limit_open,
        detail_limit_unawarded=args.detail_limit_unawarded,
        detail_limit_awarded=args.detail_limit_awarded,
        with_bid_summaries=args.with_bid_summaries,
        email=args.email,
        dry_run=args.dry_run,
    )
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
