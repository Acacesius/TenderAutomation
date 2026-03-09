.PHONY: help setup setup-user login crawl rank dashboard hunter test-openclaw preflight

PYTHON ?= python3

help:
	@echo "Available targets:"
	@echo "  make setup         - install dependencies + playwright browser"
	@echo "  make setup-user    - run interactive .env setup"
	@echo "  make login         - capture local Playwright auth state"
	@echo "  make crawl         - sync tenders + detail harvest + export"
	@echo "  make rank          - rank open tenders"
	@echo "  make dashboard     - launch Streamlit dashboard"
	@echo "  make hunter        - run daily hunter workflow"
	@echo "  make test-openclaw - smoke-test OpenClaw wrappers"
	@echo "  make preflight     - repo shareability checks"

setup:
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -r requirements.txt
	$(PYTHON) -m playwright install chromium

setup-user:
	$(PYTHON) setup_user.py

login:
	$(PYTHON) login_once.py

crawl:
	$(PYTHON) nunavut_tenders_pipeline.py sync-list
	$(PYTHON) nunavut_tenders_pipeline.py sync-details --section open --limit 40 --headless
	$(PYTHON) nunavut_tenders_pipeline.py sync-details --section unawarded --limit 20 --headless
	$(PYTHON) nunavut_tenders_pipeline.py sync-details --section awarded --limit 10 --headless
	$(PYTHON) nunavut_tenders_pipeline.py export
	$(PYTHON) nunavut_tenders_pipeline.py verify-export

rank:
	$(PYTHON) rank_tenders.py --section open

dashboard:
	$(PYTHON) -m streamlit run tender_dashboard.py

hunter:
	$(PYTHON) daily_tender_hunter.py --with-bid-summaries --dry-run

test-openclaw:
	$(PYTHON) test_openclaw_tools.py top
	$(PYTHON) test_openclaw_tools.py rank
	$(PYTHON) test_openclaw_tools.py digest --dry-run

preflight:
	$(PYTHON) check_repo_ready.py
