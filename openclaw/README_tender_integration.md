# OpenClaw + Lobster Integration (Local-First)

This project keeps the Python tender pipeline and SQLite DB as source of truth.
OpenClaw orchestrates the pipeline via deterministic wrappers in `openclaw_tender_tools.py`.

## Files
- `openclaw_tender_tools.py`: callable wrappers for refresh, detail harvest, ranking, tender inspection, digest generation.
- `lobster/tender_morning_digest.lobster.json`: morning orchestration workflow.
- `lobster/tender_refresh_and_rank.lobster.json`: refresh/rank + inspect workflow.
- `lobster/tender_inspect_tender.lobster.json`: inspect single tender workflow.

## Tool Wrappers
- `refresh_tender_index(max_pages=220, seed_home_only=False)`
- `harvest_tender_details(section='open', limit=40, headless=True)`
- `rank_open_tenders(top_n=20, include_no_text=True, persist_latest=True)`
- `get_top_open_tenders(top_n=10, min_score=0, decision=None)`
- `get_tender_detail(reference)`
- `generate_bid_workspace_summary(reference, allow_llm=False)`
- `generate_daily_digest(..., send_email=False, email_approved=False)`
- `inspect_tender(reference, include_bid_helper=True, allow_llm=False)`

## Approval Boundaries
- `generate_daily_digest(send_email=True, email_approved=False)` returns an error and does not send.
- `allow_llm=True` only works if `OPENAI_API_KEY` is present; otherwise rules-only mode still works.

## Local-First Notes
- Uses local SQLite `data/tenders.db`.
- Uses local outputs under `data/documents/`, `data/extracted_text/`, `data/ranking/`, `data/daily_digest/`, `data/bid_workspace/`.
- No Docker required.

## Minimal Example
```python
import openclaw_tender_tools as tools

refresh = tools.refresh_tender_index()
harvest = tools.harvest_tender_details(section="open", limit=30)
ranked = tools.rank_open_tenders(top_n=10)
inspect = tools.inspect_tender(reference=ranked["top"][0]["reference"])
print(tools.to_json(inspect))
```
