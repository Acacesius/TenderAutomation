# Setup Guide (New User)

## 1. Clone + Environment
```bash
git clone <your-repo-url>
cd tender-scraper
python3 -m venv .venv
source .venv/bin/activate
make setup
```

## 2. Configure Your Company/User Info
```bash
cp .env.example .env
python setup_user.py
```

Required values:
- `TENDER_COMPANY_NAME`
- `TENDER_CONTACT_PERSON`
- `TENDER_COMPANY_EMAIL`

Optional values:
- `TENDER_COMPANY_PHONE`
- `TENDER_COMPANY_ADDRESS`
- SMTP values (`TENDER_SMTP_*`, `TENDER_EMAIL_*`)
- `OPENAI_API_KEY`

## 3. Create Local Playwright Auth State
```bash
python login_once.py
```

Follow browser prompts to complete the Nunavut Tenders email/registration flow, then save auth state.

## 4. First Run
```bash
make crawl
make rank
make dashboard
```

## 5. Daily Hunter (Dry Run)
```bash
make hunter
```

## 6. Optional Email Digest
After SMTP is configured in `.env`:
```bash
python daily_tender_hunter.py --with-bid-summaries --email
```

## 7. Preflight Before Sharing
```bash
python check_repo_ready.py
```

## 8. Common Issues
- `Missing required profile configuration`: rerun `python setup_user.py`.
- `storage_state` or login errors: rerun `python login_once.py`.
- Playwright browser missing: `python -m playwright install chromium`.
- Dashboard empty: run `make crawl` and `make rank` first.
