"""YouTube Data API v3 with your own Google login (OAuth, desktop app).

Files (both in DATA_DIR, never committed, never printed):
  client_secret.json  downloaded from Google Cloud (Desktop app client)
  youtube_token.json  written after the one-time browser sign-in

Quota: 10,000 units/day by default. playlistItems.insert/delete = 50 units
(~200 writes a day); list calls = 1 unit.
Watch Later (playlist id "WL") cannot be read or written through the API.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube"]


class YouTubeAuthError(RuntimeError):
    pass


def load_credentials(data_dir: Path, *, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token = Path(data_dir) / "youtube_token.json"
    secret = Path(data_dir) / "client_secret.json"
    creds = None
    if token.exists():
        creds = Credentials.from_authorized_user_file(str(token), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            token.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except Exception as exc:  # revoked / expired refresh token
            log.warning("youtube: token refresh failed (%s); sign in again", type(exc).__name__)
    if not interactive:
        raise YouTubeAuthError("not signed in: run `python -m ytdigest yt-auth`")
    if not secret.exists():
        raise YouTubeAuthError(f"missing {secret} (download the Desktop OAuth client JSON)")
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    token.write_text(creds.to_json(), encoding="utf-8")
    return creds


class YouTube:
    def __init__(self, service) -> None:
        self.svc = service

    @classmethod
    def connect(cls, data_dir: Path, *, interactive: bool = False) -> "YouTube":
        from googleapiclient.discovery import build

        creds = load_credentials(data_dir, interactive=interactive)
        return cls(build("youtube", "v3", credentials=creds, cache_discovery=False))

    def my_channel(self) -> dict:
        r = self.svc.channels().list(part="snippet", mine=True).execute()
        items = r.get("items", [])
        return {"id": items[0]["id"], "title": items[0]["snippet"]["title"]} if items else {}

    def my_playlists(self) -> list[dict]:
        out, token = [], None
        while True:
            r = self.svc.playlists().list(
                part="snippet,contentDetails", mine=True, maxResults=50, pageToken=token
            ).execute()
            for it in r.get("items", []):
                out.append(
                    {
                        "id": it["id"],
                        "title": it["snippet"]["title"],
                        "count": it["contentDetails"]["itemCount"],
                    }
                )
            token = r.get("nextPageToken")
            if not token:
                return out

    def find_playlist(self, title: str) -> dict | None:
        t = title.casefold().strip()
        return next((p for p in self.my_playlists() if p["title"].casefold().strip() == t), None)

    def create_playlist(self, title: str, privacy: str = "private") -> dict:
        r = self.svc.playlists().insert(
            part="snippet,status",
            body={"snippet": {"title": title}, "status": {"privacyStatus": privacy}},
        ).execute()
        return {"id": r["id"], "title": title, "count": 0}

    def playlist_items(self, playlist_id: str) -> list[dict]:
        """[{item_id, video_id, title}] for a playlist you own."""
        out, token = [], None
        while True:
            r = self.svc.playlistItems().list(
                part="snippet,contentDetails", playlistId=playlist_id, maxResults=50, pageToken=token
            ).execute()
            for it in r.get("items", []):
                sn = it["snippet"]
                out.append(
                    {
                        "item_id": it["id"],
                        "video_id": it["contentDetails"]["videoId"],
                        "title": sn["title"],
                        "description": sn.get("description", ""),
                        "channel_id": sn.get("videoOwnerChannelId", ""),
                        "channel_title": sn.get("videoOwnerChannelTitle", ""),
                        "published": it["contentDetails"].get("videoPublishedAt", ""),
                    }
                )
            token = r.get("nextPageToken")
            if not token:
                return out

    def video_details(self, video_ids: list[str]) -> list[dict]:
        """Title/channel/published for public videos (1 quota unit per 50 ids)."""
        out = []
        for i in range(0, len(video_ids), 50):
            r = self.svc.videos().list(part="snippet", id=",".join(video_ids[i : i + 50])).execute()
            for it in r.get("items", []):
                sn = it["snippet"]
                out.append(
                    {
                        "video_id": it["id"],
                        "title": sn["title"],
                        "description": sn.get("description", ""),
                        "channel_id": sn.get("channelId", ""),
                        "channel_title": sn.get("channelTitle", ""),
                        "published": sn.get("publishedAt", ""),
                    }
                )
        return out

    def add_to_playlist(self, playlist_id: str, video_id: str) -> str:
        r = self.svc.playlistItems().insert(
            part="snippet",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        ).execute()
        return r["id"]

    def remove_item(self, item_id: str) -> None:
        self.svc.playlistItems().delete(id=item_id).execute()
