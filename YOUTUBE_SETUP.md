# Connect YouTube Studio to Media Production

Media Production uses its own local browser automation to operate YouTube Studio. This connection does **not** use the YouTube Data API, Google OAuth client credentials, or a third-party publishing platform.

## Install the local browser

On the Ubuntu computer that runs the Media Production background service, run the installer again:

```bash
curl -fsSL https://raw.githubusercontent.com/camelkazembe1-stack/media-production/main/install-local.sh -o /tmp/install-media-production.sh && bash /tmp/install-media-production.sh
```

The installer creates a private Python environment, installs Playwright and its Chromium browser, and configures the background service.

## Connect your channel

1. Open the Media Production dashboard on the same computer.
2. Click **Connect YouTube**.
3. A Chromium browser window opens at your YouTube Studio channel.
4. Sign in normally with the Google account that owns your channel. Complete any Google verification yourself.
5. Leave the browser signed in, then return to Media Production.

The browser profile is stored privately at:

`~/.local/share/media-production/youtube-studio-profile`

Do not share this profile; it contains your signed-in browser session.

## Publishing

When a video reaches its scheduled time, Media Production opens the saved YouTube Studio session in a background browser, uploads the video, fills in its title and description, and submits the publish flow. A delivery is marked successful only after Studio displays its publication confirmation.

YouTube Studio can change its interface, require extra verification, or restrict automated browser activity. If the expected controls are unavailable, the item remains eligible for retry and the error is recorded. Keep the Ubuntu computer powered on and connected to the internet at scheduled upload times.

## Important

- No YouTube Data API is used by this integration.
- No third-party publishing/automation service is used.
- This is browser automation of YouTube Studio, not a special private YouTube installation.
- Google sign-in and channel security checks remain under Google's control.
- The existing `youtube_integration.py` OAuth/API module is retained in the repository for reference but is no longer imported by the publishing service.
- Facebook, Instagram, and TikTok integrations are unchanged.
