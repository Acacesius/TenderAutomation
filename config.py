#!/usr/bin/env python3
"""Centralized configuration for the Nunavut tender scraper project."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _strip_quotes(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        return v[1:-1]
    return v


def load_dotenv_file(env_path: Path, override: bool = False) -> None:
    """Load KEY=VALUE entries from .env into process env."""
    if not env_path.exists() or not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[len("export ") :].strip()

        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue

        value = _strip_quotes(value.strip())
        if not override and key in os.environ:
            continue
        os.environ[key] = value


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _env_int(key: str, default: int) -> int:
    raw = _env(key, str(default))
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(key: str, default: bool = False) -> bool:
    raw = _env(key, "1" if default else "0").lower()
    return raw in {"1", "true", "yes", "on"}


def _as_path(value: str, base_dir: Path) -> Path:
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = (base_dir / p).resolve()
    return p


@dataclass(frozen=True)
class Settings:
    project_root: Path
    base_url: str

    data_dir: Path
    state_dir: Path
    logs_dir: Path

    db_path: Path
    auth_file: Path

    documents_dir: Path
    html_dir: Path
    extracted_text_dir: Path
    exports_dir: Path
    ranking_dir: Path
    daily_digest_dir: Path
    bid_workspace_dir: Path

    openclaw_dir: Path
    lobster_dir: Path

    company_name: str
    contact_person: str
    company_email: str
    company_phone: str
    company_address: str

    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    email_from: str
    email_to: str
    smtp_use_ssl: bool

    openai_api_key: str
    openclaw_enabled: bool


def load_settings() -> Settings:
    project_root = Path(__file__).resolve().parent
    load_dotenv_file(project_root / ".env", override=False)

    data_dir = _as_path(_env("TENDER_DATA_DIR", "data"), project_root)
    state_dir = _as_path(_env("TENDER_STATE_DIR", "state"), project_root)
    logs_dir = _as_path(_env("TENDER_LOG_DIR", "logs"), project_root)

    db_path = _as_path(_env("TENDER_DB_PATH", str(data_dir / "tenders.db")), project_root)
    auth_file = _as_path(_env("TENDER_AUTH_FILE", str(state_dir / "nunavut_tenders_auth.json")), project_root)

    documents_dir = _as_path(_env("TENDER_DOC_DIR", str(data_dir / "documents")), project_root)
    html_dir = _as_path(_env("TENDER_HTML_DIR", str(data_dir / "html")), project_root)
    extracted_text_dir = _as_path(_env("TENDER_TEXT_DIR", str(data_dir / "extracted_text")), project_root)
    exports_dir = _as_path(_env("TENDER_EXPORT_DIR", str(data_dir / "exports")), project_root)
    ranking_dir = _as_path(_env("TENDER_RANKING_DIR", str(data_dir / "ranking")), project_root)
    daily_digest_dir = _as_path(_env("TENDER_DAILY_DIGEST_DIR", str(data_dir / "daily_digest")), project_root)
    bid_workspace_dir = _as_path(_env("TENDER_BID_WORKSPACE_DIR", str(data_dir / "bid_workspace")), project_root)

    openclaw_dir = _as_path(_env("TENDER_OPENCLAW_DIR", "openclaw"), project_root)
    lobster_dir = _as_path(_env("TENDER_LOBSTER_DIR", "lobster"), project_root)

    return Settings(
        project_root=project_root,
        base_url=_env("TENDER_BASE_URL", "https://www.nunavuttenders.ca/"),
        data_dir=data_dir,
        state_dir=state_dir,
        logs_dir=logs_dir,
        db_path=db_path,
        auth_file=auth_file,
        documents_dir=documents_dir,
        html_dir=html_dir,
        extracted_text_dir=extracted_text_dir,
        exports_dir=exports_dir,
        ranking_dir=ranking_dir,
        daily_digest_dir=daily_digest_dir,
        bid_workspace_dir=bid_workspace_dir,
        openclaw_dir=openclaw_dir,
        lobster_dir=lobster_dir,
        company_name=_env("TENDER_COMPANY_NAME", ""),
        contact_person=_env("TENDER_CONTACT_PERSON", ""),
        company_email=_env("TENDER_COMPANY_EMAIL", ""),
        company_phone=_env("TENDER_COMPANY_PHONE", ""),
        company_address=_env("TENDER_COMPANY_ADDRESS", ""),
        smtp_host=_env("TENDER_SMTP_HOST", ""),
        smtp_port=_env_int("TENDER_SMTP_PORT", 465),
        smtp_user=_env("TENDER_SMTP_USER", ""),
        smtp_pass=_env("TENDER_SMTP_PASS", ""),
        email_from=_env("TENDER_EMAIL_FROM", ""),
        email_to=_env("TENDER_EMAIL_TO", ""),
        smtp_use_ssl=_env_bool("TENDER_SMTP_USE_SSL", True),
        openai_api_key=_env("OPENAI_API_KEY", ""),
        openclaw_enabled=_env_bool("TENDER_OPENCLAW_ENABLED", True),
    )


def ensure_runtime_dirs(s: Settings) -> None:
    paths = [
        s.data_dir,
        s.state_dir,
        s.logs_dir,
        s.documents_dir,
        s.html_dir,
        s.extracted_text_dir,
        s.exports_dir,
        s.ranking_dir,
        s.daily_digest_dir,
        s.bid_workspace_dir,
    ]
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)


def missing_required_profile_fields(s: Settings) -> list[str]:
    missing: list[str] = []
    if not s.company_name:
        missing.append("TENDER_COMPANY_NAME")
    if not s.contact_person:
        missing.append("TENDER_CONTACT_PERSON")
    if not s.company_email:
        missing.append("TENDER_COMPANY_EMAIL")
    return missing


def validate_required_profile(s: Settings) -> None:
    missing = missing_required_profile_fields(s)
    if missing:
        raise ValueError(
            "Missing required profile configuration: " + ", ".join(missing) + ". "
            "Run: python setup_user.py"
        )


def smtp_ready(s: Settings) -> tuple[bool, list[str]]:
    required = {
        "TENDER_SMTP_HOST": s.smtp_host,
        "TENDER_SMTP_PORT": str(s.smtp_port) if s.smtp_port else "",
        "TENDER_SMTP_USER": s.smtp_user,
        "TENDER_SMTP_PASS": s.smtp_pass,
        "TENDER_EMAIL_FROM": s.email_from,
        "TENDER_EMAIL_TO": s.email_to,
    }
    missing = [k for k, v in required.items() if not str(v).strip()]
    return len(missing) == 0, missing


settings = load_settings()
ensure_runtime_dirs(settings)
