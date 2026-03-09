#!/usr/bin/env python3
"""Local CLI smoke tests for openclaw_tender_tools wrappers."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import openclaw_tender_tools as tools


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Smoke-test OpenClaw tender wrappers locally")
    sub = parser.add_subparsers(dest="command", required=True)

    top_p = sub.add_parser("top", help="Get top open tenders")
    top_p.add_argument("--top", type=int, default=10, help="Top N to return")
    top_p.add_argument("--min-score", type=int, default=0, help="Minimum score filter")
    top_p.add_argument("--decision", default="", help="Optional decision filter (pursue/review/pass)")

    detail_p = sub.add_parser("detail", help="Get tender detail for a reference")
    detail_p.add_argument("--reference", required=True, help="Tender reference, e.g. 'RFT 123456'")

    rank_p = sub.add_parser("rank", help="Re-rank open tenders")
    rank_p.add_argument("--top", type=int, default=15, help="Top N to include in payload")
    rank_p.add_argument("--include-no-text", action="store_true", help="Include tenders missing extracted text")
    rank_p.add_argument("--no-persist-latest", action="store_true", help="Do not overwrite latest ranking files")

    digest_p = sub.add_parser("digest", help="Generate daily digest")
    digest_p.add_argument("--top", type=int, default=10)
    digest_p.add_argument("--with-bid-summaries", action="store_true")
    digest_p.add_argument("--allow-llm-for-bid-summaries", action="store_true")
    digest_p.add_argument("--llm-approved", action="store_true")
    digest_p.add_argument("--send-email", action="store_true")
    digest_p.add_argument("--email-approved", action="store_true")
    digest_p.add_argument("--dry-run", action="store_true")

    return parser


def main() -> int:
    args = _build_parser().parse_args()

    if args.command == "top":
        result = tools.get_top_open_tenders(
            top_n=max(1, int(args.top)),
            min_score=int(args.min_score),
            decision=args.decision.strip() or None,
        )
        _print_json(result)
        return 0 if result.get("ok") else 1

    if args.command == "detail":
        result = tools.get_tender_detail(reference=args.reference)
        _print_json(result)
        return 0 if result.get("ok") else 1

    if args.command == "rank":
        result = tools.rank_open_tenders(
            top_n=max(1, int(args.top)),
            include_no_text=bool(args.include_no_text),
            persist_latest=not bool(args.no_persist_latest),
        )
        _print_json(result)
        return 0 if result.get("ok") else 1

    if args.command == "digest":
        result = tools.generate_daily_digest(
            top=max(1, int(args.top)),
            with_bid_summaries=bool(args.with_bid_summaries),
            allow_llm_for_bid_summaries=bool(args.allow_llm_for_bid_summaries),
            llm_approved=bool(args.llm_approved),
            send_email=bool(args.send_email),
            email_approved=bool(args.email_approved),
            dry_run=bool(args.dry_run),
        )
        _print_json(result)
        return 0 if result.get("ok") else 1

    _print_json({"ok": False, "error": f"unknown command: {args.command}"})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
