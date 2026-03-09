#!/usr/bin/env python3
"""Interactive first-run setup for local .env configuration."""

from __future__ import annotations

from pathlib import Path

from config import load_dotenv_file, load_settings, missing_required_profile_fields, settings, smtp_ready

ENV_PATH = settings.project_root / ".env"


def parse_env(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values

    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def prompt_value(label: str, current: str, optional: bool = False) -> str:
    if current:
        raw = input(f"{label} [{current}]: ").strip()
        return raw if raw else current

    suffix = " (optional)" if optional else ""
    while True:
        raw = input(f"{label}{suffix}: ").strip()
        if raw or optional:
            return raw
        print("This field is required.")


def confirm_overwrite(key: str, old: str, new: str) -> bool:
    if old == new:
        return True
    if not old:
        return True
    answer = input(f"{key} is already set to '{old}'. Overwrite? [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


def render_env(values: dict[str, str]) -> str:
    ordered_keys = [
        "TENDER_COMPANY_NAME",
        "TENDER_CONTACT_PERSON",
        "TENDER_COMPANY_EMAIL",
        "TENDER_COMPANY_PHONE",
        "TENDER_COMPANY_ADDRESS",
        "TENDER_SMTP_HOST",
        "TENDER_SMTP_PORT",
        "TENDER_SMTP_USER",
        "TENDER_SMTP_PASS",
        "TENDER_SMTP_USE_SSL",
        "TENDER_EMAIL_FROM",
        "TENDER_EMAIL_TO",
        "OPENAI_API_KEY",
        "TENDER_OPENCLAW_ENABLED",
        "TENDER_BASE_URL",
        "TENDER_DB_PATH",
        "TENDER_AUTH_FILE",
    ]

    comments = {
        "TENDER_COMPANY_NAME": "# Required profile",
        "TENDER_SMTP_HOST": "\n# Optional SMTP settings (for daily digest emails)",
        "OPENAI_API_KEY": "\n# Optional AI enhancement",
        "TENDER_OPENCLAW_ENABLED": "\n# Optional feature toggles / advanced paths",
    }

    lines = [
        "# Local user configuration for tender-scraper",
        "# This file is ignored by git. Do not commit secrets.",
    ]

    for key in ordered_keys:
        if key in comments:
            lines.append(comments[key])
        val = values.get(key, "")
        lines.append(f"{key}={val}")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    existing = parse_env(ENV_PATH)

    print("Tender Scraper user setup")
    print(f"Config file: {ENV_PATH}")
    print("Press Enter to keep existing values.\n")

    proposed = existing.copy()
    proposed["TENDER_COMPANY_NAME"] = prompt_value("Company name", existing.get("TENDER_COMPANY_NAME", ""))
    proposed["TENDER_CONTACT_PERSON"] = prompt_value("Contact person", existing.get("TENDER_CONTACT_PERSON", ""))
    proposed["TENDER_COMPANY_EMAIL"] = prompt_value("Company email", existing.get("TENDER_COMPANY_EMAIL", ""))
    proposed["TENDER_COMPANY_PHONE"] = prompt_value("Company phone", existing.get("TENDER_COMPANY_PHONE", ""), optional=True)
    proposed["TENDER_COMPANY_ADDRESS"] = prompt_value("Company address", existing.get("TENDER_COMPANY_ADDRESS", ""), optional=True)

    print("\nSMTP configuration (optional):")
    proposed["TENDER_SMTP_HOST"] = prompt_value("SMTP host", existing.get("TENDER_SMTP_HOST", ""), optional=True)
    proposed["TENDER_SMTP_PORT"] = prompt_value("SMTP port", existing.get("TENDER_SMTP_PORT", "465"), optional=True) or "465"
    proposed["TENDER_SMTP_USER"] = prompt_value("SMTP user", existing.get("TENDER_SMTP_USER", ""), optional=True)
    proposed["TENDER_SMTP_PASS"] = prompt_value("SMTP password", existing.get("TENDER_SMTP_PASS", ""), optional=True)
    proposed["TENDER_SMTP_USE_SSL"] = prompt_value("Use SMTP SSL (true/false)", existing.get("TENDER_SMTP_USE_SSL", "true"), optional=True) or "true"
    proposed["TENDER_EMAIL_FROM"] = prompt_value("Email from address", existing.get("TENDER_EMAIL_FROM", ""), optional=True)
    proposed["TENDER_EMAIL_TO"] = prompt_value("Email recipients (comma-separated)", existing.get("TENDER_EMAIL_TO", ""), optional=True)

    print("\nOptional integrations:")
    proposed["OPENAI_API_KEY"] = prompt_value("OpenAI API key", existing.get("OPENAI_API_KEY", ""), optional=True)
    proposed["TENDER_OPENCLAW_ENABLED"] = prompt_value(
        "Enable OpenClaw workflows (true/false)", existing.get("TENDER_OPENCLAW_ENABLED", "true"), optional=True
    ) or "true"

    proposed.setdefault("TENDER_BASE_URL", existing.get("TENDER_BASE_URL", "https://www.nunavuttenders.ca/"))
    proposed.setdefault("TENDER_DB_PATH", existing.get("TENDER_DB_PATH", "data/tenders.db"))
    proposed.setdefault("TENDER_AUTH_FILE", existing.get("TENDER_AUTH_FILE", "state/nunavut_tenders_auth.json"))

    final_values = existing.copy()
    for key, new_val in proposed.items():
        old_val = existing.get(key, "")
        if confirm_overwrite(key, old_val, new_val):
            final_values[key] = new_val
        else:
            final_values[key] = old_val

    ENV_PATH.write_text(render_env(final_values), encoding="utf-8")

    print("\nSaved .env successfully.")

    # Quick status summary after write.
    load_dotenv_file(ENV_PATH, override=True)
    current = load_settings()
    missing_profile = missing_required_profile_fields(current)
    smtp_ok, smtp_missing = smtp_ready(current)

    if missing_profile:
        print("Profile config incomplete: " + ", ".join(missing_profile))
    else:
        print("Profile config looks complete.")

    if smtp_ok:
        print("SMTP config is complete.")
    else:
        print("SMTP config incomplete (optional): " + ", ".join(smtp_missing))

    print("\nNext steps:")
    print("1. python login_once.py")
    print("2. make crawl")
    print("3. make rank")
    print("4. make dashboard")
    print("5. python check_repo_ready.py")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
