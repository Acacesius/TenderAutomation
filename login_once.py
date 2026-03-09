from playwright.sync_api import sync_playwright

from config import settings

STATE_DIR = settings.state_dir
STATE_DIR.mkdir(parents=True, exist_ok=True)
AUTH_FILE = settings.auth_file

def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()

        page.goto("https://www.nunavuttenders.ca/", wait_until="networkidle")

        print("\nBrowser opened.")
        print("1. Click a tender ref")
        print("2. Complete the registration / email flow manually")
        print("3. Make sure you reach the tender detail or download page")
        print("4. Come back here and press Enter\n")

        input("Press Enter after you are fully signed in and the page works... ")

        context.storage_state(path=str(AUTH_FILE))
        print(f"Saved auth state to: {AUTH_FILE}")

        browser.close()

if __name__ == "__main__":
    main()
