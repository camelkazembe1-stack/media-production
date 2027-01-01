# Connect YouTube Data API v3 to Media Production

Media Production uploads directly through Google's official YouTube Data API v3. It does not use YouTube Studio browser automation or a third-party publishing service.

## 1. Prepare the OAuth client

In the Google Cloud project where YouTube Data API v3 is enabled:

1. Create an OAuth 2.0 client with application type **Desktop app**.
2. Configure the OAuth consent screen as External if authorizing a personal Google account.
3. Add the Google account that owns/manages the YouTube channel as a test user while the app is in Testing.
4. Download the OAuth client JSON. Keep it private; never commit it to GitHub or paste its contents into chat.

## 2. Install the local service

Run the repository's `install-local.sh` installer. It installs the Google API client libraries and creates the private configuration directory.

Copy the downloaded JSON to:

`~/.config/media-production/youtube-client-secret.json`

Protect it:

```bash
chmod 600 ~/.config/media-production/youtube-client-secret.json
```

The systemd service reads this path from `MEDIA_PRODUCTION_YOUTUBE_CLIENT_SECRETS`.

## 3. Authorize the channel once

Open the Media Production dashboard on the same Ubuntu computer and click **Connect YouTube**. A browser opens for Google's OAuth consent. Sign in with the Google account that owns/manages the target channel and approve YouTube upload access.

The resulting refresh token is stored at:

`~/.local/share/media-production/youtube-token.json`

The token file is private (mode 0600). Do not share it or commit it.

## 4. Scheduled publishing

At the scheduled time, the local service uploads the video using a resumable YouTube Data API v3 upload and requests `privacyStatus=public`. Uploads run in the background; no browser window is needed after the one-time OAuth authorization. The local queue retains failed videos for retry.

A successful API response returns the YouTube video ID and URL in the delivery event log.

## Important notes

- YouTube Data API v3 is an official Google API. Google Cloud OAuth setup is required.
- OAuth apps in External / Testing may have refresh-token lifetime restrictions. If authorization expires, reconnect the channel or complete Google's publishing/verification requirements applicable to the project.
- YouTube may apply API quota and channel eligibility restrictions. The code does not bypass those restrictions.
- Never upload the OAuth JSON or token file to GitHub.
