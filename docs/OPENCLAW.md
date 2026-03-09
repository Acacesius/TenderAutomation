# OpenClaw + Lobster Guide

## What Is Included
- Python wrappers: `openclaw_tender_tools.py`
- Local test CLI: `test_openclaw_tools.py`
- Lobster workflows:
  - `lobster/tender_morning_digest.lobster.json`
  - `lobster/tender_refresh_and_rank.lobster.json`
  - `lobster/tender_inspect_tender.lobster.json`

## Local Wrapper Smoke Tests
Run without full orchestrator runtime:
```bash
python test_openclaw_tools.py top
python test_openclaw_tools.py rank
python test_openclaw_tools.py digest --dry-run
```

## Wrapper Behavior Notes
- `generate_daily_digest(send_email=True, email_approved=False)` returns an error by design.
- LLM path requires both:
  - `allow_llm_for_bid_summaries=True`
  - `OPENAI_API_KEY` set in `.env`

## Suggested Validation Flow
1. `python test_openclaw_tools.py top`
2. `python test_openclaw_tools.py rank`
3. `python test_openclaw_tools.py digest --dry-run`
4. `python test_openclaw_tools.py detail --reference "<reference>"`

## Shareability Notes
- Workflows in `lobster/` are safe to commit.
- Do not commit local `.env` or auth state in `state/`.
- Wrapper paths are now config-driven through `config.py` + `.env`.
