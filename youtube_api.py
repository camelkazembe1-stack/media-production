"""Official YouTube Data API v3 adapter for Media Production.

OAuth client JSON and refresh token remain on the local Ubuntu machine.
No third-party publishing service and no browser automation are used for uploads.
"""
from __future__ import annotations

import os
import subprocess
import threading
import webbrowser
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

DATA = Path(os.getenv("MEDIA_PRODUCTION_DATA", str(Path.home() / ".local/share/media-production"))).expanduser()
CLIENT_FILE = Path(os.getenv(
    "MEDIA_PRODUCTION_YOUTUBE_CLIENT_SECRETS",
    str(Path.home() / ".config/media-production/youtube-client-secret.json"),
)).expanduser()
TOKEN_FILE = DATA / "youtube-token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
_lock = threading.RLock()
_connecting = False
_last_error = ""


def _open_firefox(url: str, new: int = 0, autoraise: bool = True) -> bool:
    """Open the OAuth URL with Firefox explicitly, not Python's default browser."""
    browser = Path(os.getenv("MEDIA_PRODUCTION_FIREFOX", "/usr/bin/firefox")).expanduser()
    if not browser.is_file():
        raise FileNotFoundError(f"Firefox executable not found: {browser}")
    subprocess.Popen(
        [str(browser), "--new-tab", url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def _save_credentials(credentials: Credentials) -> None:
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    TOKEN_FILE.write_text(credentials.to_json(), encoding="utf-8")
    TOKEN_FILE.chmod(0o600)


def _credentials() -> Credentials | None:
    if not TOKEN_FILE.is_file():
        return None
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _save_credentials(creds)
    return creds if creds.valid else None


def connection_status() -> dict:
    exists = TOKEN_FILE.is_file()
    try:
        creds = _credentials()
        connected = bool(creds and creds.valid)
        error = ""
    except Exception as exc:
        connected, error = False, str(exc)
    return {
        "connected": connected,
        "configured": CLIENT_FILE.is_file(),
        "method": "youtube_data_api_v3",
        "profile_exists": exists,
        "message": "YouTube Data API authorization is saved locally." if connected else
                   ("OAuth client JSON is missing." if not CLIENT_FILE.is_file() else
                    "Connect your Google account to authorize YouTube uploads."),
        "last_error": error or _last_error,
    }


def _authorize() -> None:
    global _connecting, _last_error
    original_browser_open = webbrowser.open
    try:
        if not CLIENT_FILE.is_file():
            raise FileNotFoundError(
                f"OAuth client JSON not found at {CLIENT_FILE}. Copy your downloaded Desktop app JSON there."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
        # run_local_server normally delegates to Python's default browser.
        # Temporarily route that one OAuth launch directly to Firefox.
        webbrowser.open = _open_firefox
        try:
            credentials = flow.run_local_server(
                host="localhost", port=0, open_browser=True,
                authorization_prompt_message="Authorize Media Production to upload to your YouTube channel: {url}",
                success_message="YouTube authorization completed. You can close this browser tab and return to Media Production.",
                access_type="offline", prompt="consent",
            )
        finally:
            webbrowser.open = original_browser_open
        _save_credentials(credentials)
        _last_error = ""
    except Exception as exc:
        _last_error = str(exc)
    finally:
        webbrowser.open = original_browser_open
        _connecting = False


def start_connect() -> dict:
    global _connecting, _last_error
    with _lock:
        if _connecting:
            return {"started": True, "message": "Google authorization is already running in your browser."}
        if not CLIENT_FILE.is_file():
            return {"started": False, "message": f"OAuth client JSON is missing: {CLIENT_FILE}"}
        _connecting = True
        _last_error = ""
        threading.Thread(target=_authorize, name="youtube-oauth", daemon=True).start()
    return {
        "started": True,
        "message": "Google authorization is opening in Firefox. Sign in with the Google account that owns your YouTube channel and approve YouTube upload access. This is a one-time setup; scheduled uploads run without a browser.",
    }


def publish_video(video: dict) -> tuple[bool, str]:
    path = Path(video.get("stored_path", ""))
    if not path.is_file():
        return False, "Video file is missing from the private bucket."
    try:
        credentials = _credentials()
        if not credentials:
            return False, "YouTube is not authorized. Use Connect YouTube to complete Google OAuth authorization."
        youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
        expected_channel = os.getenv("MEDIA_PRODUCTION_YOUTUBE_CHANNEL_ID", "UCaqSg_W8gBDt4mgKd3PLuSQ")
        channel_response = youtube.channels().list(part="id", mine=True).execute()
        channel_items = channel_response.get("items", [])
        if not channel_items or channel_items[0].get("id") != expected_channel:
            actual = channel_items[0].get("id") if channel_items else "no channel returned"
            return False, f"Authorized YouTube channel mismatch. Expected {expected_channel}; received {actual}."
        title = str(video.get("title") or path.stem)[:100]
        description = str(video.get("description") or "")[:5000]
        request = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": title,
                    "description": description,
                    "categoryId": "22",
                },
                "status": {
                    "privacyStatus": "public",
                    "selfDeclaredMadeForKids": False,
                },
            },
            media_body=MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True),
        )
        response = None
        while response is None:
            _status, response = request.next_chunk()
        video_id = response.get("id")
        if not video_id:
            return False, "YouTube API returned no video ID after upload."
        check = youtube.videos().list(part="snippet,status", id=video_id).execute()
        uploaded = check.get("items", [])
        if not uploaded:
            return False, f"Upload returned video ID {video_id}, but the video was not found in the channel's uploaded videos."
        actual_privacy = uploaded[0].get("status", {}).get("privacyStatus")
        actual_channel = uploaded[0].get("snippet", {}).get("channelId")
        if actual_channel != expected_channel:
            return False, f"Video {video_id} exists but belongs to unexpected channel {actual_channel}."
        if actual_privacy != "public":
            return False, f"Video {video_id} uploaded but YouTube reports privacy status {actual_privacy}, not public."
        return True, f"YouTube Data API v3 confirmed the video in the authorized channel as Public. Video ID: {video_id}; URL: https://youtu.be/{video_id}"
    except Exception as exc:
        global _last_error
        _last_error = str(exc)
        return False, f"YouTube Data API v3 upload failed: {exc}"
