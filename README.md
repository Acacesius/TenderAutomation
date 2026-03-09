# Nunavut Tender Scraper

Local-first Ubuntu project to crawl Nunavut tenders, index them in SQLite, harvest detail pages, download PDFs, extract text, capture vendor/award data, rank open opportunities, and run a Streamlit dashboard + daily hunter automation.

## Features
- Crawl listing/history pages from `nunavuttenders.ca`
- Maintain tender index in local SQLite (`data/tenders.db`)
- Harvest tender detail pages with Playwright auth state
- Download tender PDFs and extract text (PyMuPDF)
- Capture vendor registrations and award info
- Rank open tenders by business-fit model
- Generate daily digest (optionally email via SMTP)
- Provide OpenClaw wrappers and Lobster workflows
- Provide Streamlit dashboard for operations and inspection

## Architecture Overview
- `config.py`: central config loader (`.env`) + runtime directories
- `nunavut_tenders_pipeline.py`: main crawl/detail/export pipeline
- `rank_tenders.py`: ranking model + CSV/JSON outputs
- `daily_tender_hunter.py`: orchestration workflow + digest/email
- `openclaw_tender_tools.py`: deterministic wrappers for OpenClaw/Lobster
- `tender_dashboard.py`: local Streamlit interface
- `setup_user.py`: first-run CLI setup for `.env`

## Repo Structure
- `config.py`: centralized settings
- `setup_user.py`: interactive user setup
- `check_repo_ready.py`: git/share preflight checks
- `docs/SETUP.md`: onboarding guide
- `docs/OPENCLAW.md`: OpenClaw + Lobster usage
- `lobster/`: workflow JSON files
- `openclaw/`: integration notes
- `ops/systemd/`: service/timer unit templates
- `data/`: runtime outputs (ignored by git)
- `state/`: Playwright auth state (ignored by git)
- `logs/`: runtime logs (ignored by git)

## Prerequisites
- Ubuntu 24.x
- Python 3.11+
- `pip`
- Internet access for scraping + Playwright browser install

## Installation
```bash
cd ~/hermesramco/tender-scraper
python3 -m venv .venv
source .venv/bin/activate
make setup
```

## First-Time Setup
```bash
cp .env.example .env
python setup_user.py
python login_once.py
```

`setup_user.py` asks for company/contact fields and optional SMTP/OpenAI values, then writes `.env` safely.

## Run the Crawler
```bash
make crawl
```

Equivalent core commands:
```bash
python nunavut_tenders_pipeline.py sync-list
python nunavut_tenders_pipeline.py sync-details --section open --limit 40 --headless
python nunavut_tenders_pipeline.py sync-details --section unawarded --limit 20 --headless
python nunavut_tenders_pipeline.py sync-details --section awarded --limit 10 --headless
python nunavut_tenders_pipeline.py export
python nunavut_tenders_pipeline.py verify-export
```

## Run Ranking
```bash
make rank
```

## Run Dashboard
```bash
make dashboard
```

## Run Daily Hunter
```bash
make hunter
```

For live email mode (requires SMTP in `.env`):
```bash
python daily_tender_hunter.py --with-bid-summaries --email
```

## Test OpenClaw Wrappers
```bash
make test-openclaw
```

Or direct:
```bash
python test_openclaw_tools.py top
python test_openclaw_tools.py rank
python test_openclaw_tools.py digest --dry-run
```

## Enable systemd Timer
Service files: `ops/systemd/nunavut-daily-hunter.service` and `ops/systemd/nunavut-daily-hunter.timer`

Example (from project root):
```bash
mkdir -p ~/.config/systemd/user
cp ops/systemd/nunavut-daily-hunter.service ~/.config/systemd/user/
cp ops/systemd/nunavut-daily-hunter.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now nunavut-daily-hunter.timer
systemctl --user list-timers | grep nunavut-daily-hunter
```

## Troubleshooting
- Missing profile config: run `python setup_user.py`.
- Missing Playwright auth: run `python login_once.py`.
- Playwright browser missing: run `python -m playwright install chromium`.
- PDF text extraction missing: ensure `PyMuPDF` is installed.
- SMTP skipped: verify `TENDER_SMTP_*` and `TENDER_EMAIL_*` values in `.env`.

## Secrets and `.env`
- Keep secrets/user data only in `.env`.
- `.env` is ignored by git.
- Use `.env.example` as safe template for coworkers.

## Playwright Auth Notes
- Auth state is stored at `state/nunavut_tenders_auth.json`.
- This file is local-only and ignored by git.
- Each coworker should run `python login_once.py` on their own machine.

## OpenClaw / Lobster Notes
- Lobster workflow files live under `lobster/`.
- Wrapper entrypoint: `openclaw_tender_tools.py`.
- Extra usage docs: `docs/OPENCLAW.md`.

## Sharing With Coworkers
Before sharing:
```bash
python check_repo_ready.py
```

Then initialize git and commit:
```bash
git init
git add .
git commit -m "Initial tender scraper shareable release"
```
