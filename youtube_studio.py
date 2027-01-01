"""YouTube Studio browser integration; no YouTube Data API or third-party publisher."""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

DATA = Path(os.getenv("MEDIA_PRODUCTION_DATA", str(Path.home() / ".local/share/media-production"))).expanduser()
PROFILE = DATA / "youtube-studio-profile"
CHANNEL_ID = os.getenv("MEDIA_PRODUCTION_YOUTUBE_CHANNEL_ID", "UCaqSg_W8gBDt4mgKd3PLuSQ")
UPLOAD_URL = f"https://studio.youtube.com/channel/{CHANNEL_ID}/videos/upload"
DIAGNOSTICS = DATA / "youtube-diagnostics"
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



def _capture_diagnostics(page, video_id: str, reason: str) -> str:
    """Save local-only evidence when Studio's upload UI is not as expected."""
    DIAGNOSTICS.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"{stamp}-{video_id}"
    details = {
        "reason": reason,
        "url": page.url,
        "title": page.title(),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "file_input_count": page.locator('input[type="file"]').count(),
        "file_inputs": page.locator('input[type="file"]').evaluate_all(
            "(els) => els.map(e => ({type:e.type,accept:e.accept,multiple:e.multiple,visible:!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length)}))"
        ),
        "body_text": page.locator("body").inner_text(timeout=10000)[:12000],
    }
    try:
        page.screenshot(path=str(DIAGNOSTICS / f"{stem}.png"), full_page=True)
    except Exception as exc:
        details["screenshot_error"] = str(exc)
    try:
        (DIAGNOSTICS / f"{stem}.html").write_text(page.content(), encoding="utf-8")
    except Exception as exc:
        details["html_error"] = str(exc)
    (DIAGNOSTICS / f"{stem}.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return str(DIAGNOSTICS / f"{stem}.json")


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
                str(PROFILE), headless=os.getenv("MEDIA_PRODUCTION_YOUTUBE_HEADLESS", "0") == "1",
                viewport={"width": 1440, "height": 960},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(5000)
            if "accounts.google.com" in page.url or "signin" in page.url.lower():
                raise RuntimeError("YouTube Studio sign-in has expired. Click Connect YouTube and sign in again.")
            # Studio may create its file input only after the upload dialog is opened.
            file_inputs = page.locator('input[type="file"]')
            if file_inputs.count() == 0:
                select_files = page.get_by_role("button", name="Select files", exact=False)
                if select_files.count():
                    select_files.first.click(timeout=15000)
                file_inputs.first.wait_for(state="attached", timeout=45000)
            else:
                file_inputs.first.wait_for(state="attached", timeout=45000)
            file_inputs.first.set_input_files(str(path), timeout=60000)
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
        reason = "YouTube Studio timed out while opening the upload interface or waiting for publication confirmation. " + str(exc)
        diagnostic_path = ""
        if "page" in locals():
            try:
                diagnostic_path = _capture_diagnostics(page, str(video.get("id", "unknown")), reason)
            except Exception as diagnostic_error:
                diagnostic_path = f"Diagnostic capture also failed: {diagnostic_error}"
        _last_error = reason + (f" Diagnostics saved locally: {diagnostic_path}" if diagnostic_path else "")
        return False, _last_error
    except Exception as exc:
        reason = str(exc)
        diagnostic_path = ""
        if "page" in locals():
            try:
                diagnostic_path = _capture_diagnostics(page, str(video.get("id", "unknown")), reason)
            except Exception as diagnostic_error:
                diagnostic_path = f"Diagnostic capture also failed: {diagnostic_error}"
        _last_error = reason + (f" Diagnostics saved locally: {diagnostic_path}" if diagnostic_path else "")
        return False, _last_error
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        _lock.release()
