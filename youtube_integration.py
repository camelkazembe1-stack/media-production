"""Direct YouTube OAuth and upload adapter for Media Production (standard library only)."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse, parse_qs
from urllib.request import Request, urlopen

DATA = Path(os.getenv("MEDIA_PRODUCTION_DATA", str(Path.home() / ".local/share/media-production"))).expanduser()
OAUTH_DIR = DATA / "oauth"
TOKEN_FILE = OAUTH_DIR / "youtube.json"
REDIRECT_URI = os.getenv("MEDIA_PRODUCTION_YOUTUBE_REDIRECT_URI", "http://127.0.0.1:8080/oauth/youtube/callback")
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
UPLOAD_ENDPOINT = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPE = "openid email https://www.googleapis.com/auth/youtube.upload"
_pending: dict[str, str] = {}


def _credentials() -> tuple[str, str]:
    client_id = os.getenv("MEDIA_PRODUCTION_GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("MEDIA_PRODUCTION_GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise RuntimeError("YouTube is not configured. Add MEDIA_PRODUCTION_GOOGLE_CLIENT_ID and MEDIA_PRODUCTION_GOOGLE_CLIENT_SECRET to ~/.config/media-production.env.")
    return client_id, client_secret


def authorization_url() -> str:
    client_id, _ = _credentials()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    _pending[state] = verifier
    query = urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "select_account consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return AUTH_ENDPOINT + "?" + query


def _request(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None) -> dict:
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=90) as response:
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Google API returned HTTP {exc.code}: {detail[:1200]}") from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach Google: {exc.reason}") from exc
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"_raw": raw}


def complete_callback(params: dict) -> str:
    error = (params.get("error") or [""])[0]
    if error:
        raise RuntimeError("Google authorization was not completed: " + error)
    state = (params.get("state") or [""])[0]
    code = (params.get("code") or [""])[0]
    verifier = _pending.pop(state, None)
    if not state or not code or not verifier:
        raise RuntimeError("Authorization state is missing, expired, or invalid. Start Connect YouTube again.")
    client_id, client_secret = _credentials()
    token = _request(TOKEN_ENDPOINT, urlencode({
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
    if not token.get("access_token"):
        raise RuntimeError("Google did not return an access token: " + json.dumps(token)[:1000])
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600))
    # Capture the signed-in Google account so the dashboard identifies the Gmail used.
    profile = _request(
        "https://openidconnect.googleapis.com/v1/userinfo",
        headers={"Authorization": "Bearer " + token["access_token"]},
    )
    token["google_email"] = profile.get("email", "")
    token["google_email_verified"] = bool(profile.get("email_verified", False))
    if not token.get("refresh_token") and TOKEN_FILE.exists():
        old = json.loads(TOKEN_FILE.read_text())
        token["refresh_token"] = old.get("refresh_token")
    OAUTH_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    OAUTH_DIR.chmod(0o700)
    TOKEN_FILE.write_text(json.dumps(token))
    TOKEN_FILE.chmod(0o600)
    return "Your YouTube channel is now authorized with Media Production."


def connection_status() -> dict:
    connected = False
    if TOKEN_FILE.exists():
        try:
            token = json.loads(TOKEN_FILE.read_text())
            connected = bool(token.get("refresh_token") or (
                token.get("access_token") and token.get("expires_at", 0) > time.time()
            ))
        except (OSError, ValueError):
            connected = False
    google_email = ""
    if connected:
        try:
            google_email = json.loads(TOKEN_FILE.read_text()).get("google_email", "")
        except (OSError, ValueError):
            pass
    return {"connected": connected, "platform": "youtube", "google_email": google_email,
            "configured": bool(os.getenv("MEDIA_PRODUCTION_GOOGLE_CLIENT_ID") and os.getenv("MEDIA_PRODUCTION_GOOGLE_CLIENT_SECRET"))}


def _access_token() -> str:
    if not TOKEN_FILE.exists():
        raise RuntimeError("YouTube is not connected. Use Connect YouTube in the dashboard first.")
    token = json.loads(TOKEN_FILE.read_text())
    if token.get("access_token") and token.get("expires_at", 0) > time.time() + 60:
        return token["access_token"]
    refresh = token.get("refresh_token")
    if not refresh:
        raise RuntimeError("YouTube authorization expired. Connect YouTube again.")
    client_id, client_secret = _credentials()
    refreshed = _request(TOKEN_ENDPOINT, urlencode({
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh, "grant_type": "refresh_token",
    }).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
    if not refreshed.get("access_token"):
        raise RuntimeError("Google token refresh failed: " + json.dumps(refreshed)[:1000])
    token.update(refreshed)
    token["refresh_token"] = refresh
    token["expires_at"] = int(time.time()) + int(token.get("expires_in", 3600))
    TOKEN_FILE.write_text(json.dumps(token))
    TOKEN_FILE.chmod(0o600)
    return token["access_token"]


def publish_video(video: dict) -> tuple[bool, str]:
    path = Path(video.get("stored_path", ""))
    if not path.is_file():
        return False, "Video file is missing from the private bucket."
    try:
        access = _access_token()
        metadata = {
            "snippet": {
                "title": str(video.get("title") or path.stem)[:100],
                "description": str(video.get("description") or "")[:5000],
                "categoryId": "22",
            },
            "status": {"privacyStatus": os.getenv("MEDIA_PRODUCTION_YOUTUBE_PRIVACY", "public")},
        }
        # Start one resumable session and capture Google's Location response header.
        init_req = Request(
            UPLOAD_ENDPOINT + "?uploadType=resumable&part=snippet,status",
            data=json.dumps(metadata).encode(),
            headers={"Authorization": "Bearer " + access,
                     "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Type": "video/mp4",
                     "X-Upload-Content-Length": str(path.stat().st_size)},
        )
        # The first metadata request above is not used; create one session and capture Location.
        with urlopen(init_req, timeout=90) as response:
            session_url = response.headers.get("Location")
        if not session_url:
            raise RuntimeError("Google did not return a resumable upload URL.")
        parsed = urlparse(session_url)
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=900)
        try:
            connection.putrequest("PUT", parsed.path + (("?" + parsed.query) if parsed.query else ""))
            connection.putheader("Authorization", "Bearer " + access)
            connection.putheader("Content-Type", "video/mp4")
            connection.putheader("Content-Length", str(path.stat().st_size))
            connection.endheaders()
            with path.open("rb") as source:
                while True:
                    chunk = source.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    connection.send(chunk)
            response = connection.getresponse()
            raw_result = response.read()
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"YouTube upload returned HTTP {response.status}: {raw_result.decode('utf-8', 'replace')[:1200]}")
            result = json.loads(raw_result.decode("utf-8"))
        finally:
            connection.close()
        video_id = result.get("id")
        if not video_id:
            raise RuntimeError("YouTube upload response did not include a video ID.")
        return True, "YouTube video published: https://www.youtube.com/watch?v=" + video_id
    except Exception as exc:
        return False, str(exc)
