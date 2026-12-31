"""YouTube Studio browser integration; no YouTube Data API or third-party publisher."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

DATA = Path(os.getenv("MEDIA_PRODUCTION_DATA", str(Path.home() / ".local/share/media-production"))).expanduser()
PROFILE = DATA / "youtube-studio-profile"
CHANNEL_ID = os.getenv("MEDIA_PRODUCTION_YOUTUBE_CHANNEL_ID", "UCaqSg_W8gBDt4mgKd3PLuSQ")
UPLOAD_URL = f"https://studio.youtube.com/channel/{CHANNEL_ID}/videos/upload"
_lock = threading.RLock()
_connecting = False
_last_error = ""


def connection_status() -> dict:
    profile_exists = PROFILE.exists() and any(PROFILE.iterdir())
    return {
        "connected": bool(profile_exists),
        "configured": True,
        "method": "youtube_studio_browser",
        "profile_exists": bool(profile_exists),
        "message": "YouTube Studio browser profile is present." if profile_exists
                   else "Click Connect YouTube and sign in to your channel in the opened browser.",
        "last_error": _last_error,
    }


def _open_login_browser() -> None:
    global _connecting, _last_error
    try:
        PROFILE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(PROFILE), headless=False, viewport={"width": 1440, "height": 960},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            # Leave the normal browser open for the owner to sign in and select the channel.
            while context.pages:
                time.sleep(2)
            context.close()
    except Exception as exc:
        _last_error = str(exc)
    finally:
        _connecting = False


def start_connect() -> dict:
    global _connecting, _last_error
    with _lock:
        if _connecting:
            return {"started": True, "message": "The YouTube sign-in browser is already open."}
        _connecting = True
        _last_error = ""
        threading.Thread(target=_open_login_browser, name="youtube-studio-login", daemon=True).start()
    return {
        "started": True,
        "message": "A browser window is opening. Sign in to the Google account that owns your channel, then close the browser window. Your signed-in session is saved privately.",
    }


def publish_video(video: dict) -> tuple[bool, str]:
    global _last_error
    path = Path(video.get("stored_path", ""))
    if not path.is_file():
        return False, "Video file is missing from the private bucket."
    if not PROFILE.exists():
        return False, "YouTube is not connected. Click Connect YouTube and sign in to YouTube Studio first."
    if not _lock.acquire(blocking=False):
        return False, "YouTube Studio browser is busy; this video will be retried."
    context = None
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(PROFILE), headless=True, viewport={"width": 1440, "height": 960},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(5000)
            if "accounts.google.com" in page.url or "signin" in page.url.lower():
                raise RuntimeError("YouTube Studio sign-in has expired. Click Connect YouTube and sign in again.")
            file_input = page.locator('input[type="file"]').first
            file_input.set_input_files(str(path), timeout=60000)
            title = str(video.get("title") or path.stem)[:100]
            description = str(video.get("description") or "")[:5000]
            title_box = page.locator('textarea').first
            title_box.wait_for(state="visible", timeout=90000)
            title_box.fill(title)
            description_box = page.locator('textarea').nth(1)
            description_box.wait_for(state="visible", timeout=30000)
            description_box.fill(description)
            # Advance through YouTube Studio's upload details and checks screens.
            for _ in range(3):
                next_button = page.get_by_role("button", name="Next", exact=True)
                next_button.wait_for(state="visible", timeout=90000)
                next_button.click()
                page.wait_for_timeout(1200)
            public_option = page.get_by_text("Public", exact=True)
            if public_option.count():
                public_option.last.click()
            publish_button = page.get_by_role("button", name="Publish", exact=True)
            publish_button.wait_for(state="visible", timeout=90000)
            publish_button.click()
            page.get_by_text("Video published", exact=False).wait_for(timeout=120000)
            _last_error = ""
            return True, "YouTube Studio confirmed publication."
    except PlaywrightTimeoutError as exc:
        _last_error = "YouTube Studio did not show the expected upload control or publication confirmation. " + str(exc)
        return False, _last_error
    except Exception as exc:
        _last_error = str(exc)
        return False, _last_error
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        _lock.release()
