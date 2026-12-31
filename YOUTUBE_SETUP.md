# Connect YouTube to Media Production

This connects the local Media Production service directly to Google's official YouTube Data API. No third-party automation platform is used.

## 1. Create the Google API credentials

1. Open the Google Cloud Console: https://console.cloud.google.com/
2. Create or select a project for Media Production.
3. Enable **YouTube Data API v3** in APIs & Services → Library.
4. Configure the OAuth consent screen. If the app is in Testing, add the Google account that owns the YouTube channel as a test user.
5. Create an OAuth client ID. Choose **Web application** and add this exact authorized redirect URI:

   `http://127.0.0.1:8080/oauth/youtube/callback`

6. Copy the client ID and client secret. Do not put either value in GitHub, Vercel, or this chat.

Google may require OAuth verification before an app can be used by users outside its test-user list. This setup is intended for the channel owner's own authorization.

## 2. Add credentials to the local service

On the Ubuntu computer where Media Production is installed, run:

```bash
curl -fsSL https://raw.githubusercontent.com/camelkazembe1-stack/media-production/main/configure-youtube.sh -o /tmp/configure-youtube.sh && bash /tmp/configure-youtube.sh
```

Enter the client ID and client secret when prompted. The script stores them in `~/.config/media-production.env` with owner-only permissions and restarts the local service.

## 3. Authorize the channel

Open the Media Production dashboard on the same computer and select **Connect YouTube**. Sign in to the Google account that owns the intended YouTube channel and approve the YouTube upload permission.

The service receives the OAuth callback on localhost, stores its refresh token in the private application data directory, and refreshes access tokens automatically. Never share the token file.

## Notes

- The local computer and Media Production service must be running and online at scheduled upload time.
- The first upload uses YouTube's official resumable upload endpoint. Video data is streamed in chunks rather than loaded all at once.
- YouTube API quota, channel eligibility, privacy settings, and Google's OAuth testing/verification rules still apply.
- The YouTube adapter is implemented. Facebook, Instagram, and TikTok remain separate integrations and are not changed by this work.
