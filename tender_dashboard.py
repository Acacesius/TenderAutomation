#!/usr/bin/env python3
"""Local Streamlit dashboard for Nunavut tender intelligence."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime
from importlib import import_module
from pathlib import Path

import pandas as pd
import streamlit as st

import bid_helper
import rank_tenders
from config import settings, smtp_ready

DB_PATH = settings.db_path
DIGEST_JSON_PATH = settings.daily_digest_dir / "latest_digest.json"
DIGEST_MD_PATH = settings.daily_digest_dir / "latest_digest.md"
LATEST_OPEN_RANKING_CSV = settings.ranking_dir / "latest_open_tenders.csv"
LATEST_OPEN_RANKING_JSON = settings.ranking_dir / "latest_open_tenders.json"
OPENCLAW_TOOLS_PATH = settings.project_root / "openclaw_tender_tools.py"
OPENCLAW_README_PATH = settings.openclaw_dir / "README_tender_integration.md"
LOBSTER_MORNING_PATH = settings.lobster_dir / "tender_morning_digest.lobster.json"
LOBSTER_REFRESH_PATH = settings.lobster_dir / "tender_refresh_and_rank.lobster.json"
LOBSTER_INSPECT_PATH = settings.lobster_dir / "tender_inspect_tender.lobster.json"

TEXT_COLUMNS = [
    "reference",
    "section_status",
    "title",
    "tender_type",
    "primary_category",
    "decision",
    "closing_raw",
    "location_fob",
    "matched_positive",
    "matched_negative",
    "disqualifiers",
    "reasoning",
    "detail_url",
    "pdf_path",
    "extracted_text_path",
]
NUMERIC_COLUMNS = [
    "tender_id",
    "score",
    "fit_score",
    "risk_score",
    "competition_penalty",
    "disqualifier_penalty",
    "vendor_count",
]
RANKED_COLUMNS = list(rank_tenders.RankedTender.__dataclass_fields__.keys())


def _normalize_key_part(value: object) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return "na"
    return "".join(ch if ch.isalnum() else "_" for ch in raw).strip("_") or "na"


def make_widget_key(
    prefix: str,
    tender_id: object = None,
    tender_type: object = None,
    reference: object = None,
    idx: object = None,
    suffix: object = None,
) -> str:
    parts = [_normalize_key_part(prefix)]
    if tender_id not in (None, "", 0, "0"):
        parts.append(f"id_{_normalize_key_part(tender_id)}")
    else:
        parts.append(f"type_{_normalize_key_part(tender_type)}")
        parts.append(f"ref_{_normalize_key_part(reference)}")
        if idx is not None:
            parts.append(f"idx_{_normalize_key_part(idx)}")
    if suffix is not None:
        parts.append(_normalize_key_part(suffix))
    return "__".join(parts)


@st.cache_data(ttl=120)
def load_awards(db_path: str) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
        return pd.read_sql_query(
            """
            SELECT
                a.reference,
                a.vendor_name,
                a.award_value,
                a.award_date,
                a.location_fob,
                t.section_status,
                t.pdf_path,
                t.extracted_text_path,
                t.detail_url
            FROM award_info a
            LEFT JOIN tenders t ON t.id = a.tender_id
            ORDER BY COALESCE(a.award_date, '') DESC, a.id DESC
            """,
            conn,
        )
    finally:
        conn.close()


@st.cache_data(ttl=120)
def load_overview_counts(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                LOWER(TRIM(COALESCE(section_status, 'unknown'))) AS section_status,
                COUNT(*) AS c
            FROM tenders
            GROUP BY LOWER(TRIM(COALESCE(section_status, 'unknown')))
            """
        ).fetchall()
        section_counts = {r["section_status"]: int(r["c"]) for r in rows}

        out = {
            "total": int(conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]),
            "open": section_counts.get("open", 0),
            "unawarded": section_counts.get("unawarded", 0),
            "awarded": section_counts.get("awarded", 0),
            "unknown": section_counts.get("unknown", 0),
            "pdf_count": int(conn.execute("SELECT COUNT(*) FROM tenders WHERE TRIM(COALESCE(pdf_path,'')) != ''").fetchone()[0]),
            "text_count": int(conn.execute("SELECT COUNT(*) FROM tenders WHERE TRIM(COALESCE(extracted_text_path,'')) != ''").fetchone()[0]),
            "award_records": int(conn.execute("SELECT COUNT(*) FROM award_info").fetchone()[0]),
            "vendor_rows": int(conn.execute("SELECT COUNT(*) FROM vendor_registrations").fetchone()[0]),
            "missing_detail_url": int(conn.execute("SELECT COUNT(*) FROM tenders WHERE TRIM(COALESCE(detail_url,'')) = '' ").fetchone()[0]),
            "missing_pdf": int(conn.execute("SELECT COUNT(*) FROM tenders WHERE TRIM(COALESCE(pdf_path,'')) = '' ").fetchone()[0]),
            "missing_text": int(conn.execute("SELECT COUNT(*) FROM tenders WHERE TRIM(COALESCE(extracted_text_path,'')) = '' ").fetchone()[0]),
            "awarded_missing_award_info": int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM tenders
                    WHERE LOWER(TRIM(COALESCE(section_status,'unknown')))='awarded'
                      AND COALESCE(has_award_info,0)=0
                    """
                ).fetchone()[0]
            ),
            "section_counts": section_counts,
            "open_with_text": int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM tenders
                    WHERE LOWER(TRIM(COALESCE(section_status,'')))='open'
                      AND TRIM(COALESCE(extracted_text_path,'')) != ''
                    """
                ).fetchone()[0]
            ),
            "open_with_pdf": int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM tenders
                    WHERE LOWER(TRIM(COALESCE(section_status,'')))='open'
                      AND TRIM(COALESCE(pdf_path,'')) != ''
                    """
                ).fetchone()[0]
            ),
        }

        out["crawl_pages"] = int(conn.execute("SELECT COUNT(*) FROM crawl_pages").fetchone()[0])
        return out
    finally:
        conn.close()


@st.cache_data(ttl=120)
def load_award_info_for_reference(reference: str, db_path: str) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
        return pd.read_sql_query(
            """
            SELECT
                a.award_ref_number,
                a.award_description,
                a.vendor_name,
                a.award_value,
                a.award_date,
                a.location_fob,
                a.vendor_is_nni,
                a.vendor_is_nti,
                a.vendor_is_local,
                a.nni_adjustment,
                a.significant_subcontracting,
                a.bid_analysis_url,
                a.bid_analysis_path,
                a.scraped_utc
            FROM award_info a
            LEFT JOIN tenders t ON t.id = a.tender_id
            WHERE LOWER(TRIM(COALESCE(a.reference, ''))) = LOWER(TRIM(?))
               OR LOWER(TRIM(COALESCE(t.reference, ''))) = LOWER(TRIM(?))
            ORDER BY COALESCE(a.award_date,''), a.id DESC
            """,
            conn,
            params=(reference, reference),
        )
    finally:
        conn.close()


@st.cache_data(ttl=120)
def load_vendor_preview_for_reference(reference: str, db_path: str, limit_rows: int = 20) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
        return pd.read_sql_query(
            """
            SELECT
                v.vendor_name,
                v.email_address,
                v.contact_person,
                v.phone_number,
                v.scraped_utc
            FROM vendor_registrations v
            JOIN tenders t ON t.id = v.tender_id
            WHERE LOWER(TRIM(COALESCE(t.reference, ''))) = LOWER(TRIM(?))
            ORDER BY v.id DESC
            LIMIT ?
            """,
            conn,
            params=(reference, int(limit_rows)),
        )
    finally:
        conn.close()


@st.cache_data(ttl=60)
def load_latest_digest() -> dict | None:
    if not DIGEST_JSON_PATH.exists():
        return None
    try:
        return json.loads(DIGEST_JSON_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _normalize_ranked_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        out = pd.DataFrame(columns=RANKED_COLUMNS)
        out["section_status_norm"] = ""
        return out

    normalized_cols = {col: col.strip().lower() for col in df.columns}
    out = df.rename(columns=normalized_cols).copy()

    if "description" in out.columns and "title" not in out.columns:
        out["title"] = out["description"]

    for col in RANKED_COLUMNS:
        if col not in out.columns:
            out[col] = 0 if col in NUMERIC_COLUMNS else ""

    for col in TEXT_COLUMNS:
        out[col] = out[col].fillna("").astype(str).str.strip()

    for col in NUMERIC_COLUMNS:
        out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0)

    out["section_status_norm"] = out["section_status"].str.lower().str.strip()
    out = out[RANKED_COLUMNS + ["section_status_norm"]]
    return out


@st.cache_data(ttl=120)
def load_ranked_open_tenders_with_health(db_path: str, include_no_text_in_fallback: bool) -> tuple[pd.DataFrame, dict]:
    health = {
        "ranking_csv_path": str(LATEST_OPEN_RANKING_CSV),
        "ranking_csv_exists": LATEST_OPEN_RANKING_CSV.exists(),
        "ranking_csv_loaded": False,
        "ranking_csv_rows": 0,
        "rows_after_open_filter": 0,
        "fallback_to_db_used": False,
        "source": "none",
        "messages": [],
    }

    ranked_df = pd.DataFrame(columns=RANKED_COLUMNS)

    if LATEST_OPEN_RANKING_CSV.exists():
        try:
            csv_df = pd.read_csv(LATEST_OPEN_RANKING_CSV)
            health["ranking_csv_rows"] = int(len(csv_df))
            csv_df = _normalize_ranked_df(csv_df)
            open_csv = csv_df[csv_df["section_status_norm"] == "open"].copy()
            health["rows_after_open_filter"] = int(len(open_csv))
            if not open_csv.empty:
                ranked_df = open_csv
                health["ranking_csv_loaded"] = True
                health["source"] = "latest_open_tenders.csv"
            else:
                health["messages"].append("Ranking CSV loaded but produced zero OPEN rows after normalization/filtering.")
        except Exception as exc:
            health["messages"].append(f"Ranking CSV load failed: {exc}")
    else:
        health["messages"].append("Ranking CSV not found.")

    if ranked_df.empty:
        health["fallback_to_db_used"] = True
        try:
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            try:
                ranked = rank_tenders.rank_tenders(conn, section="open", include_no_text=include_no_text_in_fallback)
            finally:
                conn.close()

            if ranked:
                ranked_df = _normalize_ranked_df(pd.DataFrame([asdict(r) for r in ranked]))
                ranked_df = ranked_df[ranked_df["section_status_norm"] == "open"].copy()
                health["source"] = "db_rank_tenders"
                health["messages"].append("Using DB fallback ranking computed in-process.")
            else:
                health["messages"].append("DB fallback ranking returned zero rows.")
        except Exception as exc:
            health["messages"].append(f"DB fallback ranking failed: {exc}")

    if ranked_df.empty:
        # Last-resort fallback: expose open tenders from DB with neutral ranking values.
        try:
            conn = sqlite3.connect(db_path)
            raw = pd.read_sql_query(
                """
                SELECT
                    t.id AS tender_id,
                    t.reference,
                    t.section_status,
                    COALESCE(t.description, t.reference, '') AS title,
                    '' AS tender_type,
                    '' AS primary_category,
                    0 AS score,
                    0 AS fit_score,
                    0 AS risk_score,
                    0 AS competition_penalty,
                    0 AS disqualifier_penalty,
                    'review' AS decision,
                    COALESCE(t.closing_raw, '') AS closing_raw,
                    COALESCE(t.location_fob, '') AS location_fob,
                    COALESCE(v.vendor_count, 0) AS vendor_count,
                    '' AS matched_positive,
                    '' AS matched_negative,
                    '' AS disqualifiers,
                    'Fallback: ranking unavailable, showing DB open tenders.' AS reasoning,
                    COALESCE(t.detail_url, '') AS detail_url,
                    COALESCE(t.pdf_path, '') AS pdf_path,
                    COALESCE(t.extracted_text_path, '') AS extracted_text_path
                FROM tenders t
                LEFT JOIN (
                    SELECT tender_id, COUNT(*) AS vendor_count
                    FROM vendor_registrations
                    GROUP BY tender_id
                ) v ON v.tender_id = t.id
                WHERE LOWER(TRIM(COALESCE(t.section_status, ''))) = 'open'
                ORDER BY t.id DESC
                """,
                conn,
            )
            conn.close()
            ranked_df = _normalize_ranked_df(raw)
            ranked_df = ranked_df[ranked_df["section_status_norm"] == "open"].copy()
            health["source"] = "db_open_query_unranked"
            health["messages"].append("Using DB last-resort open-tenders fallback (neutral scores).")
        except Exception as exc:
            health["messages"].append(f"DB open fallback query failed: {exc}")

    if not ranked_df.empty:
        ranked_df = ranked_df.sort_values(["score", "fit_score"], ascending=[False, False]).reset_index(drop=True)

    health["final_rows"] = int(len(ranked_df))
    return ranked_df, health


def email_configured_status() -> tuple[bool, list[str]]:
    return smtp_ready(settings)


def _apply_open_filters(df: pd.DataFrame, prefix: str, include_min_score: bool = True) -> pd.DataFrame:
    if df.empty:
        return df

    category_opts = ["all"] + sorted(df["primary_category"].replace("", pd.NA).dropna().astype(str).unique().tolist())
    type_opts = ["all"] + sorted(df["tender_type"].replace("", pd.NA).dropna().astype(str).unique().tolist())
    decision_opts = ["all"] + sorted(df["decision"].replace("", pd.NA).dropna().astype(str).unique().tolist())

    c1, c2, c3, c4 = st.columns([1, 1, 1, 1.2])
    category = c1.selectbox("Primary Category", category_opts, key=make_widget_key(prefix, suffix="cat"))
    tender_type = c2.selectbox("Tender Type", type_opts, key=make_widget_key(prefix, suffix="type"))
    decision = c3.selectbox("Decision", decision_opts, key=make_widget_key(prefix, suffix="decision"))
    min_score = c4.slider("Minimum Score", 0, 100, 40, key=make_widget_key(prefix, suffix="min")) if include_min_score else 0

    out = df.copy()
    if category != "all":
        out = out[out["primary_category"] == category]
    if tender_type != "all":
        out = out[out["tender_type"] == tender_type]
    if decision != "all":
        out = out[out["decision"] == decision]
    if include_min_score:
        out = out[out["score"] >= min_score]

    return out.sort_values(["score", "fit_score"], ascending=[False, False]).reset_index(drop=True)


def _select_tender_from_table(df: pd.DataFrame, key: str, top_n: int | None = None) -> str | None:
    if df.empty:
        st.info("No open tenders match current filters.")
        return None

    display = df.copy()
    if top_n is not None:
        display = display.head(top_n).copy()

    table_cols = [
        "reference",
        "title",
        "score",
        "fit_score",
        "risk_score",
        "decision",
        "tender_type",
        "primary_category",
        "vendor_count",
        "closing_raw",
    ]
    table = display[table_cols].copy()

    st.dataframe(table, use_container_width=True, hide_index=True)

    choices = [f"{row.reference} | score={int(row.score)} | {row.title[:90]}" for row in display.itertuples()]
    selected_label = st.selectbox("Select tender for details", choices, key=make_widget_key("select_tender", suffix=key))
    selected_ref = selected_label.split(" | ", 1)[0] if selected_label else None
    return selected_ref


def _selected_row_by_reference(df: pd.DataFrame, reference: str | None) -> pd.Series | None:
    if not reference:
        return None
    matched = df[df["reference"] == reference]
    if matched.empty:
        return None
    return matched.iloc[0]


def _file_helper_block(
    label: str,
    path_str: str,
    key_prefix: str,
    tender_id: object = None,
    tender_type: object = None,
    reference: object = None,
    idx: object = None,
    suffix: object = None,
) -> None:
    st.markdown(f"**{label}**")
    clean = str(path_str or "").strip()
    if not clean:
        st.write("(none)")
        return

    p = Path(clean)
    abs_path = p.resolve() if p.exists() else p
    st.text_input(
        f"{label} Path",
        value=str(abs_path),
        key=make_widget_key(
            key_prefix,
            tender_id=tender_id,
            tender_type=tender_type,
            reference=reference,
            idx=idx,
            suffix=f"{suffix or 'file'}_path",
        ),
    )
    st.code(f'xdg-open "{str(abs_path)}"', language="bash")

    if p.exists() and p.is_file():
        try:
            st.link_button(f"Open {label}", p.resolve().as_uri())
        except Exception:
            st.caption("Direct file link may not open in all Streamlit setups. Use xdg-open command above.")
    else:
        st.caption("File not found at this path.")


def _read_text_preview(path_str: str, max_chars: int = 4000, max_lines: int = 80) -> str:
    clean = str(path_str or "").strip()
    if not clean:
        return "No extracted text path provided."

    p = Path(clean)
    if not p.exists() or not p.is_file():
        return f"Text file not found: {clean}"

    try:
        content = p.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return f"Unable to read text file: {exc}"

    lines = content.splitlines()
    preview = "\n".join(lines[:max_lines])
    if len(preview) > max_chars:
        preview = preview[:max_chars]
    if len(content) > len(preview):
        preview += "\n\n[preview truncated]"
    return preview


def _render_selected_tender_panel(row: pd.Series, db_path: str, panel_key: str = "detail") -> None:
    st.subheader(f"Tender Detail: {row.get('reference', '')}")
    st.write(row.get("title", ""))

    left, right = st.columns([1.1, 1.0])
    with left:
        detail_fields = [
            "tender_id",
            "reference",
            "section_status",
            "tender_type",
            "primary_category",
            "score",
            "fit_score",
            "risk_score",
            "competition_penalty",
            "decision",
            "closing_raw",
            "location_fob",
            "vendor_count",
            "reasoning",
            "matched_positive",
            "matched_negative",
            "disqualifiers",
            "pdf_path",
            "extracted_text_path",
        ]
        for col in detail_fields:
            st.write(f"**{col}**: {row.get(col, '')}")

    with right:
        _file_helper_block(
            "PDF",
            str(row.get("pdf_path", "")),
            key_prefix="detail_pdf",
            tender_id=row.get("tender_id"),
            tender_type=row.get("tender_type"),
            reference=row.get("reference"),
            suffix=panel_key,
        )
        _file_helper_block(
            "Text",
            str(row.get("extracted_text_path", "")),
            key_prefix="detail_text",
            tender_id=row.get("tender_id"),
            tender_type=row.get("tender_type"),
            reference=row.get("reference"),
            suffix=panel_key,
        )

    st.markdown("**Extracted Text Preview**")
    preview = _read_text_preview(str(row.get("extracted_text_path", "")))
    st.text_area(
        "First lines/chars",
        value=preview,
        height=260,
        key=make_widget_key(
            "text_preview",
            tender_id=row.get("tender_id"),
            tender_type=row.get("tender_type"),
            reference=row.get("reference"),
            suffix=panel_key,
        ),
    )

    st.markdown("**Award Info Preview**")
    awards = load_award_info_for_reference(str(row.get("reference", "")), db_path)
    if awards.empty:
        st.caption("No award info rows for this tender.")
    else:
        st.dataframe(awards, use_container_width=True, hide_index=True)

    st.markdown("**Vendor Registration Preview**")
    vendors = load_vendor_preview_for_reference(str(row.get("reference", "")), db_path, limit_rows=20)
    st.write(f"Vendor count (ranked): {int(row.get('vendor_count', 0))}")
    if vendors.empty:
        st.caption("No vendor registrations found for this tender.")
    else:
        st.dataframe(vendors, use_container_width=True, hide_index=True)


def _render_health_block(health: dict) -> None:
    st.markdown("**Ranking Data Health**")
    h1, h2, h3, h4 = st.columns(4)
    h1.metric("Latest CSV Loaded", "Yes" if health.get("ranking_csv_loaded") else "No")
    h2.metric("Rows Loaded From CSV", int(health.get("ranking_csv_rows", 0)))
    h3.metric("Rows After OPEN Filter", int(health.get("rows_after_open_filter", 0)))
    h4.metric("Fallback To DB Used", "Yes" if health.get("fallback_to_db_used") else "No")
    st.write(f"Ranking source in use: `{health.get('source', 'none')}`")

    messages = health.get("messages", [])
    if messages:
        for msg in messages:
            st.write(f"- {msg}")


def _render_openclaw_status_block() -> None:
    st.markdown("**OpenClaw Integration Readiness**")
    import_ok = True
    import_error = ""
    try:
        mod = import_module("openclaw_tender_tools")
        required = [
            "refresh_tender_index",
            "harvest_tender_details",
            "rank_open_tenders",
            "get_top_open_tenders",
            "get_tender_detail",
            "generate_bid_workspace_summary",
            "generate_daily_digest",
        ]
        missing = [name for name in required if not callable(getattr(mod, name, None))]
        if missing:
            import_ok = False
            import_error = f"Missing wrappers: {', '.join(missing)}"
    except Exception as exc:
        import_ok = False
        import_error = str(exc)

    checks = [
        ("Tool Wrapper File", OPENCLAW_TOOLS_PATH),
        ("Integration Readme", OPENCLAW_README_PATH),
        ("Lobster Morning Workflow", LOBSTER_MORNING_PATH),
        ("Lobster Refresh/Inspect Workflow", LOBSTER_REFRESH_PATH),
        ("Lobster Inspect Workflow", LOBSTER_INSPECT_PATH),
    ]
    rows = []
    rows.append(
        {
            "component": "OpenClaw wrappers importable",
            "path": "python import openclaw_tender_tools",
            "present": "yes" if import_ok else "no",
        }
    )
    for label, p in checks:
        rows.append(
            {
                "component": label,
                "path": str(p),
                "present": "yes" if p.exists() else "no",
            }
        )
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    workflows_present = all(p.exists() for _, p in checks[2:])
    ready = bool(import_ok and all(p.exists() for _, p in checks))
    if ready:
        st.success("OpenClaw integration files are present.")
    else:
        st.warning("Some OpenClaw integration files are missing.")
    if not import_ok and import_error:
        st.caption(f"Import error: {import_error}")
    st.caption(f"Lobster workflows present: {'yes' if workflows_present else 'no'}")


def _recompute_open_rankings_now(db_path: str) -> tuple[bool, str]:
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            ranked = rank_tenders.rank_tenders(conn, section="open", include_no_text=True)
        finally:
            conn.close()

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        stem = f"tender_rankings_open_{stamp}"
        csv_path, json_path = rank_tenders.write_rankings(ranked, stem)
        rank_tenders.copy_as_latest(
            csv_path,
            json_path,
            LATEST_OPEN_RANKING_CSV,
            LATEST_OPEN_RANKING_JSON,
        )
        return True, f"Recomputed {len(ranked)} OPEN tenders and updated latest files."
    except Exception as exc:
        return False, f"Recompute failed: {exc}"


def main() -> None:
    st.set_page_config(page_title="Nunavut Tenders Dashboard", layout="wide")
    st.title("Nunavut Tender Intelligence Dashboard")
    st.caption("Open-ranked views use latest CSV when valid, otherwise DB fallback ranking.")

    if not DB_PATH.exists():
        st.error(f"Database not found: {DB_PATH}")
        return

    include_no_text_fallback = st.sidebar.checkbox(
        "DB fallback includes tenders without extracted text",
        value=True,
        key=make_widget_key("sidebar", suffix="include_no_text_fallback"),
        help="Recommended. If disabled, DB fallback can return zero open rows when extracted text is missing.",
    )

    if st.sidebar.button("Refresh Dashboard Data", key=make_widget_key("sidebar", suffix="refresh_dashboard_data")):
        load_awards.clear()
        load_overview_counts.clear()
        load_award_info_for_reference.clear()
        load_vendor_preview_for_reference.clear()
        load_latest_digest.clear()
        load_ranked_open_tenders_with_health.clear()

    ranked_open_df, ranking_health = load_ranked_open_tenders_with_health(str(DB_PATH), include_no_text_fallback)
    awards_df = load_awards(str(DB_PATH))
    counts = load_overview_counts(str(DB_PATH))

    if ranked_open_df.empty:
        st.error("No ranked OPEN tenders are available.")
        _render_health_block(ranking_health)

    tabs = st.tabs(
        [
            "Overview",
            "Open Opportunities",
            "All Open Ranked",
            "Awards",
            "Coverage / Crawl Health",
            "Daily Hunter",
            "OpenClaw / Workflows",
            "Bid Workspace",
        ]
    )

    with tabs[0]:
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Total Tenders", counts["total"])
        m2.metric("Open", counts["open"])
        m3.metric("Unawarded", counts["unawarded"])
        m4.metric("Awarded", counts["awarded"])
        m5.metric("Unknown", counts["unknown"])

        n1, n2, n3, n4 = st.columns(4)
        n1.metric("PDFs Downloaded", counts["pdf_count"])
        n2.metric("Extracted Text Files", counts["text_count"])
        n3.metric("Award Records", counts["award_records"])
        n4.metric("Vendor Registration Rows", counts["vendor_rows"])

        _render_health_block(ranking_health)

        if not ranked_open_df.empty:
            st.subheader("Top Ranked Open Tenders")
            st.dataframe(
                ranked_open_df.head(25)[
                    [
                        "reference",
                        "title",
                        "score",
                        "fit_score",
                        "risk_score",
                        "decision",
                        "tender_type",
                        "primary_category",
                        "vendor_count",
                        "closing_raw",
                    ]
                ],
                use_container_width=True,
                hide_index=True,
            )

    with tabs[1]:
        st.subheader("Open Opportunities")
        if ranked_open_df.empty:
            st.info("No open tenders available.")
        else:
            top_n = st.slider(
                "Top N tenders",
                min_value=5,
                max_value=100,
                value=25,
                step=5,
                key=make_widget_key("open_opps", suffix="top_n"),
            )
            filtered = _apply_open_filters(ranked_open_df, prefix="open_opps", include_min_score=True)
            selected_reference = _select_tender_from_table(filtered, key="open_opps", top_n=top_n)
            row = _selected_row_by_reference(filtered, selected_reference)
            if row is not None:
                _render_selected_tender_panel(row, str(DB_PATH), panel_key="open_opps")

    with tabs[2]:
        st.subheader("All Open Ranked")
        if ranked_open_df.empty:
            st.info("No open tenders available.")
        else:
            search = st.text_input(
                "Search reference/title",
                "",
                key=make_widget_key("all_open", suffix="search"),
            ).strip().lower()
            filtered = _apply_open_filters(ranked_open_df, prefix="all_open", include_min_score=True)
            if search:
                mask = (
                    filtered["reference"].str.lower().str.contains(search, na=False)
                    | filtered["title"].str.lower().str.contains(search, na=False)
                )
                filtered = filtered[mask].reset_index(drop=True)

            st.write(f"Rows after filters: {len(filtered)}")
            selected_reference = _select_tender_from_table(filtered, key="all_open", top_n=None)
            row = _selected_row_by_reference(filtered, selected_reference)
            if row is not None:
                with st.expander("Selected Tender Details", expanded=True):
                    _render_selected_tender_panel(row, str(DB_PATH), panel_key="all_open")

    with tabs[3]:
        st.subheader("Awards")
        if awards_df.empty:
            st.info("No awards found.")
        else:
            c1, c2, c3, c4 = st.columns(4)
            ref_filter = c1.text_input("Reference contains", "", key=make_widget_key("awards", suffix="ref_filter")).strip().lower()
            vendor_filter = c2.text_input("Vendor contains", "", key=make_widget_key("awards", suffix="vendor_filter")).strip().lower()
            location_filter = c3.text_input(
                "Location contains",
                "",
                key=make_widget_key("awards", suffix="location_filter"),
            ).strip().lower()
            date_filter = c4.text_input("Award date contains", "", key=make_widget_key("awards", suffix="date_filter")).strip().lower()

            filtered = awards_df.copy()
            if ref_filter:
                filtered = filtered[filtered["reference"].fillna("").str.lower().str.contains(ref_filter)]
            if vendor_filter:
                filtered = filtered[filtered["vendor_name"].fillna("").str.lower().str.contains(vendor_filter)]
            if location_filter:
                filtered = filtered[filtered["location_fob"].fillna("").str.lower().str.contains(location_filter)]
            if date_filter:
                filtered = filtered[filtered["award_date"].fillna("").str.lower().str.contains(date_filter)]

            st.write(f"Rows after filters: {len(filtered)}")
            st.dataframe(
                filtered[["award_value", "award_date", "vendor_name", "location_fob", "reference", "section_status"]],
                use_container_width=True,
                hide_index=True,
            )

    with tabs[4]:
        st.subheader("Coverage / Crawl Health")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Crawl Pages Logged", counts["crawl_pages"])
        c2.metric("Missing detail_url", counts["missing_detail_url"])
        c3.metric("Missing PDF", counts["missing_pdf"])
        c4.metric("Missing Extracted Text", counts["missing_text"])

        d1, d2, d3, d4 = st.columns(4)
        d1.metric("Open Tenders in DB", counts["open"])
        d2.metric("Ranked OPEN in Latest File", int(ranking_health.get("rows_after_open_filter", 0)))
        d3.metric("Extracted Text Count (Open)", counts["open_with_text"])
        d4.metric("PDF Count (Open)", counts["open_with_pdf"])

        _render_health_block(ranking_health)

        if st.button("Recompute Open Rankings Now", key=make_widget_key("coverage", suffix="recompute_open_rankings")):
            ok, message = _recompute_open_rankings_now(str(DB_PATH))
            load_ranked_open_tenders_with_health.clear()
            if ok:
                st.success(message)
            else:
                st.error(message)
            st.info("Refresh dashboard data to reload from updated latest files.")

        section_df = pd.DataFrame(
            [{"section_status": k, "count": v} for k, v in counts["section_counts"].items()]
        ).sort_values("count", ascending=False)
        st.dataframe(section_df, use_container_width=True, hide_index=True)

    with tabs[5]:
        st.subheader("Daily Hunter")
        st.caption("Morning automation digest and top opportunities. Rankings are based on OPEN tenders only.")

        if st.button("Refresh Daily Hunter Files", key=make_widget_key("daily_hunter", suffix="refresh_files")):
            load_latest_digest.clear()
            st.success("Daily digest cache refreshed from disk.")

        digest = load_latest_digest()
        smtp_ready, smtp_missing = email_configured_status()
        if smtp_ready:
            st.success("Email delivery environment is configured.")
        else:
            st.warning("Email delivery is not fully configured.")
            st.write("Missing env vars: " + ", ".join(smtp_missing))

        left, right = st.columns(2)
        left.write(f"Latest digest JSON: `{DIGEST_JSON_PATH}`")
        left.write(f"Latest digest markdown: `{DIGEST_MD_PATH}`")
        right.write(f"Latest open rankings CSV: `{LATEST_OPEN_RANKING_CSV}`")
        right.write("Rankings basis: OPEN tenders only")

        if not digest:
            st.info("No latest digest found. Run daily_tender_hunter.py first.")
        else:
            summary = digest.get("summary", {})
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Generated", str(summary.get("generated_local", "-")))
            m2.metric("Open", int(summary.get("total_open", 0)))
            m3.metric("Unawarded", int(summary.get("total_unawarded", 0)))
            m4.metric("Awarded", int(summary.get("total_awarded", 0)))
            m5.metric("Top N", int(summary.get("top_n", 0)))

            top_items = digest.get("top_ranked_open_tenders", [])
            if top_items:
                st.markdown("**Top Opportunities**")
                st.dataframe(pd.DataFrame(top_items), use_container_width=True, hide_index=True)

            pursue = digest.get("high_priority_pursue", [])
            if pursue:
                st.markdown("**High-Priority Pursue**")
                st.dataframe(pd.DataFrame(pursue), use_container_width=True, hide_index=True)

            review = digest.get("review_candidates", [])
            if review:
                st.markdown("**Review Candidates Above Threshold**")
                st.dataframe(pd.DataFrame(review), use_container_width=True, hide_index=True)

            notes = digest.get("market_notes", [])
            if notes:
                st.markdown("**Market Notes**")
                for note in notes:
                    st.write(f"- {note}")

            bid_summaries = digest.get("bid_summaries", [])
            if bid_summaries:
                st.markdown("**Bid Prep Summaries**")
                for item in bid_summaries:
                    ref = item.get("reference", "")
                    path = item.get("path", "")
                    with st.expander(f"{ref} | {path}"):
                        sections = item.get("sections", {})
                        for section_name, bullets in sections.items():
                            st.markdown(f"**{section_name}**")
                            if bullets:
                                for bullet in bullets:
                                    st.write(f"- {bullet}")
                            else:
                                st.write("- (none)")

    with tabs[6]:
        st.subheader("OpenClaw / Workflows")
        st.caption("Local-first orchestration wrappers and Lobster workflow specs.")

        _render_openclaw_status_block()

        st.markdown("**Available Workflows**")
        st.write("- `lobster/tender_morning_digest.lobster.json`: refresh, harvest open details, rank open tenders, build digest.")
        st.write("- `lobster/tender_refresh_and_rank.lobster.json`: refresh/rank pipeline then inspect one tender reference.")
        st.write("- `lobster/tender_inspect_tender.lobster.json`: inspect one tender reference on demand.")
        st.write("- Approval gate required for SMTP send and optional LLM mode.")

        st.markdown("**Wrapper Entry Points**")
        st.code(
            """python - <<'PY'
import openclaw_tender_tools as t
print(t.to_json(t.refresh_tender_index()))
print(t.to_json(t.rank_open_tenders(top_n=10)))
print(t.to_json(t.generate_daily_digest(top=10, with_bid_summaries=True, send_email=False)))
PY""",
            language="bash",
        )

        st.markdown("**Inspect Tender Tool Example**")
        st.code(
            """python - <<'PY'
import openclaw_tender_tools as t
print(t.to_json(t.inspect_tender(reference='RFT_12345', include_bid_helper=True, allow_llm=False)))
PY""",
            language="bash",
        )
        st.info(
            "How to test OpenClaw locally:\n"
            "- `python test_openclaw_tools.py top`\n"
            "- `python test_openclaw_tools.py detail --reference \"RFT 123456\"`\n"
            "- `python test_openclaw_tools.py rank`\n"
            "- `python test_openclaw_tools.py digest`"
        )

    with tabs[7]:
        st.subheader("Bid Workspace")
        st.caption("Rules-only summary works offline. Optional AI path activates only when OPENAI_API_KEY is set.")

        if ranked_open_df.empty:
            st.info("No open tenders available for workspace.")
        else:
            references = ranked_open_df["reference"].astype(str).tolist()
            selected_ref = st.selectbox(
                "Choose open tender",
                references,
                key=make_widget_key("workspace", suffix="reference"),
            )
            allow_llm = st.checkbox(
                "Use optional AI enhancement (requires OPENAI_API_KEY)",
                value=False,
                key=make_widget_key("workspace", suffix="allow_llm"),
            )

            selected_row = _selected_row_by_reference(ranked_open_df, selected_ref)
            if selected_row is not None:
                st.markdown("**Tender Metadata**")
                meta_cols = st.columns(4)
                meta_cols[0].metric("Score", int(selected_row.get("score", 0)))
                meta_cols[1].metric("Decision", str(selected_row.get("decision", "")))
                meta_cols[2].metric("Vendor Count", int(selected_row.get("vendor_count", 0)))
                meta_cols[3].metric("Type", str(selected_row.get("tender_type", "")))

                st.write(f"Reference: {selected_row.get('reference', '')}")
                st.write(f"Title: {selected_row.get('title', '')}")
                st.write(f"Category: {selected_row.get('primary_category', '')}")
                st.write(f"Reasoning: {selected_row.get('reasoning', '')}")

                _file_helper_block(
                    "PDF",
                    str(selected_row.get("pdf_path", "")),
                    key_prefix="workspace_pdf",
                    tender_id=selected_row.get("tender_id"),
                    tender_type=selected_row.get("tender_type"),
                    reference=selected_row.get("reference"),
                    suffix="workspace",
                )
                _file_helper_block(
                    "Text",
                    str(selected_row.get("extracted_text_path", "")),
                    key_prefix="workspace_text_path",
                    tender_id=selected_row.get("tender_id"),
                    tender_type=selected_row.get("tender_type"),
                    reference=selected_row.get("reference"),
                    suffix="workspace",
                )

                preview = _read_text_preview(str(selected_row.get("extracted_text_path", "")))
                with st.expander("Extracted Text", expanded=False):
                    st.text_area(
                        "Extracted text content",
                        value=preview,
                        height=260,
                        key=make_widget_key(
                            "workspace_text",
                            tender_id=selected_row.get("tender_id"),
                            tender_type=selected_row.get("tender_type"),
                            reference=selected_row.get("reference"),
                        ),
                    )

                if st.button("Generate Bid Prep Summary", key=make_widget_key("workspace", suffix="generate_bid_summary")):
                    result = bid_helper.generate_bid_workspace(
                        reference=selected_ref,
                        db_path=str(DB_PATH),
                        allow_llm=bool(allow_llm),
                    )
                    if not result:
                        st.error("Unable to generate workspace summary for selected tender.")
                    else:
                        st.session_state["bid_workspace_result"] = result

                result = st.session_state.get("bid_workspace_result")
                if result and result["context"].reference == selected_ref:
                    st.markdown("### AI-Assisted Bid Prep Summary")
                    sections = result["sections"]
                    for section_name in bid_helper.SECTION_ORDER:
                        st.markdown(f"**{section_name}**")
                        bullets = sections.get(section_name, [])
                        if bullets:
                            for item in bullets:
                                st.write(f"- {item}")
                        else:
                            st.write("- (none)")

                    if st.button("Export Summary to Markdown", key=make_widget_key("workspace", suffix="export_bid_summary")):
                        out = bid_helper.export_summary(selected_ref, result["markdown"])
                        st.success(f"Exported: {out}")
                        st.code(f'xdg-open "{str(out.resolve())}"', language="bash")


if __name__ == "__main__":
    main()
