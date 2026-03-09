import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from config import settings, validate_required_profile

DB_PATH = str(settings.db_path)
AUTH_FILE = settings.auth_file
BASE_URL = settings.base_url
COMPANY_EMAIL = settings.company_email
COMPANY_NAME = settings.company_name
CONTACT_PERSON = settings.contact_person

DOC_DIR = settings.documents_dir
HTML_DIR = settings.html_dir
TEXT_DIR = settings.extracted_text_dir

for d in [DOC_DIR, HTML_DIR, TEXT_DIR]:
    d.mkdir(parents=True, exist_ok=True)


# ---------- DB ----------

def get_tenders(limit=25):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, reference, detail_url
        FROM tenders
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


# ---------- helpers ----------

def normalize_ref(ref: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", ref.strip()) or "tender"


def absolutize_url(url: str) -> str:
    return urljoin(BASE_URL, url or "")


def autofill_confirmed(page_text: str) -> bool:
    body = (page_text or "").lower()
    targets = [x for x in [COMPANY_NAME.strip().lower(), CONTACT_PERSON.strip().lower()] if x]
    if targets:
        return any(target in body for target in targets)
    return bool(COMPANY_EMAIL and COMPANY_EMAIL.lower() in body)


def save_html(ref: str, suffix: str, html: str):
    out = HTML_DIR / f"{normalize_ref(ref)}_{suffix}.html"
    out.write_text(html, encoding="utf-8")
    print(f"Saved HTML -> {out}")


def save_text(ref: str, text: str):
    out = TEXT_DIR / f"{normalize_ref(ref)}.txt"
    out.write_text(text, encoding="utf-8")
    print(f"Saved extracted text -> {out}")


# ---------- browser actions ----------

def open_tender(page, url: str) -> bool:
    url = absolutize_url(url)
    print(f"Navigating to: {url}")

    last_exc = None
    for wait_until in ["domcontentloaded", "load", "commit"]:
        try:
            page.goto(url, timeout=15000, wait_until=wait_until)
            page.wait_for_timeout(2000)
            return True
        except PlaywrightTimeoutError as exc:
            last_exc = exc
            print(f"goto timeout with wait_until={wait_until}")
        except Exception as exc:
            last_exc = exc
            print(f"goto error with wait_until={wait_until}: {exc}")

    print(f"Final navigation failure: {last_exc}")
    return False


def trigger_autofill(page) -> bool:
    email_selectors = [
        "input[name*='email' i]",
        "input[id*='email' i]",
        "input[type='email']",
        "input[type='text']",
    ]

    email_input = None
    used_selector = None
    for sel in email_selectors:
        loc = page.locator(sel)
        if loc.count() > 0:
            email_input = loc.first
            used_selector = sel
            break

    if email_input is None:
        print("No email field found")
        return False

    try:
        print(f"Trying email selector: {used_selector}")
        email_input.click()
        email_input.fill("")
        email_input.type(COMPANY_EMAIL, delay=50)
        page.wait_for_timeout(1200)

        # Site behavior: clicking second field triggers autofill.
        second_field_selectors = [
            "input[type='text']",
            "input[name*='company' i]",
            "input[name*='contact' i]",
            "input[name*='telephone' i]",
        ]

        for sel in second_field_selectors:
            candidates = page.locator(sel)
            count = candidates.count()
            for i in range(count):
                candidate = candidates.nth(i)
                try:
                    candidate.click(timeout=1000)
                    page.wait_for_timeout(1500)

                    # if company field now populated, autofill worked
                    page_text = page.locator("body").inner_text()
                    if autofill_confirmed(page_text):
                        print("Autofill triggered successfully")
                        return True
                except Exception:
                    continue

        # Fallback: maybe autofill already happened just by email entry
        page_text = page.locator("body").inner_text()
        if autofill_confirmed(page_text):
            print("Autofill appears successful")
            return True

        print("Autofill not confirmed, continuing anyway")
        return True
    except Exception as exc:
        print(f"Autofill step failed: {exc}")
        return False


def click_submit_if_present(page):
    submit_candidates = [
        "input[type='submit']",
        "button[type='submit']",
        "text=Submit",
    ]
    for sel in submit_candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                loc.first.click(timeout=2000)
                page.wait_for_timeout(2500)
                print("Clicked submit")
                return True
        except Exception:
            continue
    print("No submit button clicked")
    return False


def download_pdf(page, ref: str):
    links = page.locator("a")
    count = links.count()

    for i in range(count):
        link = links.nth(i)
        try:
            text = (link.inner_text() or "").strip()
            href = link.get_attribute("href") or ""
        except Exception:
            continue

        if ".pdf" not in text.lower() and ".pdf" not in href.lower():
            continue

        print(f"Trying PDF link: text={text!r} href={href!r}")

        # First try normal download event
        try:
            with page.expect_download(timeout=5000) as dl_info:
                link.click()
            download = dl_info.value
            out = DOC_DIR / f"{normalize_ref(ref)}.pdf"
            download.save_as(out)
            print(f"Downloaded PDF -> {out}")
            return out
        except Exception as exc:
            print(f"No direct download event: {exc}")

        # Then try new tab / popup PDF viewer
        try:
            with page.context.expect_page(timeout=5000) as new_page_info:
                link.click()
            pdf_page = new_page_info.value
            pdf_page.wait_for_load_state("domcontentloaded", timeout=10000)
            pdf_page.wait_for_timeout(2000)

            pdf_url = pdf_page.url
            print(f"PDF opened in new tab -> {pdf_url}")

            if ".pdf" in pdf_url.lower():
                out = DOC_DIR / f"{normalize_ref(ref)}.pdf"

                response = page.context.request.get(pdf_url)
                if response.ok:
                    out.write_bytes(response.body())
                    print(f"Saved PDF from popup URL -> {out}")
                    pdf_page.close()
                    return out
                else:
                    print(f"Failed to fetch PDF URL, status={response.status}")
            else:
                print("Popup opened but URL does not look like a PDF")

            pdf_page.close()

        except Exception as exc2:
            print(f"Popup/new-tab PDF handling failed: {exc2}")

    print("No PDF link found")
    return None

# ---------- PDF text extraction ----------

def extract_text_from_pdf(pdf_path: Path) -> str:
    try:
        import fitz  # PyMuPDF
    except ImportError:
        print("PyMuPDF not installed. Run: pip install pymupdf")
        return ""

    chunks = []
    doc = fitz.open(pdf_path)
    try:
        for page_num, page in enumerate(doc, start=1):
            text = page.get_text("text")
            text = text.strip()
            if text:
                chunks.append(f"\n===== PAGE {page_num} =====\n{text}")
    finally:
        doc.close()

    return "\n".join(chunks).strip()


def parse_tender_summary(text: str) -> dict:
    summary = {
        "issuer": "",
        "closing_date": "",
        "delivery_location": "",
        "description": "",
        "contact_email": "",
        "contact_phone": "",
    }

    email_match = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    if email_match:
        summary["contact_email"] = email_match.group(0)

    phone_match = re.search(r"\b\d{3}[-.]\d{3}[-.]\d{4}\b", text)
    if phone_match:
        summary["contact_phone"] = phone_match.group(0)

    closing_patterns = [
        r"(?i)closing(?: date| time)?[:\s]+([^\n]+)",
        r"(?i)tender closes?[:\s]+([^\n]+)",
        r"(?i)submission deadline[:\s]+([^\n]+)",
    ]
    for pat in closing_patterns:
        m = re.search(pat, text)
        if m:
            summary["closing_date"] = m.group(1).strip()
            break

    location_patterns = [
        r"(?i)delivery (?:location|address)[:\s]+([^\n]+)",
        r"(?i)ship to[:\s]+([^\n]+)",
        r"(?i)location[:\s]+([^\n]+)",
    ]
    for pat in location_patterns:
        m = re.search(pat, text)
        if m:
            summary["delivery_location"] = m.group(1).strip()
            break

    desc_patterns = [
        r"(?i)(?:description|scope of work|project title)[:\s]+([^\n]+)",
        r"(?i)request for tender[:\s]+([^\n]+)",
    ]
    for pat in desc_patterns:
        m = re.search(pat, text)
        if m:
            summary["description"] = m.group(1).strip()
            break

    issuer_patterns = [
        r"(?i)department[:\s]+([^\n]+)",
        r"(?i)issued by[:\s]+([^\n]+)",
        r"(?i)owner[:\s]+([^\n]+)",
    ]
    for pat in issuer_patterns:
        m = re.search(pat, text)
        if m:
            summary["issuer"] = m.group(1).strip()
            break

    return summary


def run():
    validate_required_profile(settings)
    tenders = get_tenders(limit=25)
    print(f"Processing {len(tenders)} tenders")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, slow_mo=200)
        context = browser.new_context(storage_state=str(AUTH_FILE), accept_downloads=True)

        for tid, ref, raw_url in tenders:
            print("\n" + "=" * 70)
            print(f"Opening {ref} | tender_id={tid}")

            page = context.new_page()
            try:
                ok = open_tender(page, raw_url)
                if not ok:
                    print("Failed to open")
                    continue

                print(f"Current URL after navigation: {page.url}")
                save_html(ref, "pre_autofill", page.content())

                trigger_autofill(page)
                save_html(ref, "post_autofill", page.content())

                click_submit_if_present(page)
                save_html(ref, "post_submit", page.content())

                pdf_path = download_pdf(page, ref)
                if pdf_path:
                    text = extract_text_from_pdf(pdf_path)
                    if text:
                        save_text(ref, text)
                        summary = parse_tender_summary(text)
                        print("Parsed summary:")
                        for k, v in summary.items():
                            print(f"  {k}: {v}")
                    else:
                        print("PDF downloaded but no text extracted")
                else:
                    print("No PDF downloaded")

            except Exception as exc:
                print(f"Unhandled error for {ref}: {exc}")
            finally:
                page.close()
                time.sleep(2)

        browser.close()


if __name__ == "__main__":
    run()
