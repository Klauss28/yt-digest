from pathlib import Path

import pytest

from ytdigest.db import DB, Video

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Fail loudly if any test tries to open a real socket."""
    import socket

    def guard(*a, **k):
        raise RuntimeError("network access in tests")

    monkeypatch.setattr(socket.socket, "connect", guard)


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "t.sqlite3")
    yield d
    d.close()


SEGMENTS = [
    (0.0, "Today we look at the Okta breach and how OAuth tokens were stolen."),
    (20.0, "The attackers used a support system to grab session tokens from HAR files."),
    (50.0, "Identity teams should rotate tokens and enforce phishing resistant passkeys."),
    (95.0, "Here is a demo of detecting token replay in Entra ID sign-in logs."),
    (140.0, "Thanks to our sponsor, a VPN company."),
    (190.0, "In summary: identity security is the new perimeter, monitor your OAuth apps."),
]


def make_video(vid="vidNEW00001", transcript=True, **kw) -> Video:
    v = Video(
        video_id=vid,
        channel_id="UCaaaaaaaaaaaaaaaaaaaaaa",
        channel_title="Fake Security Channel",
        title=kw.pop("title", "Okta breach explained: OAuth tokens & identity security"),
        url=f"https://www.youtube.com/watch?v={vid}",
        description="How attackers stole OAuth tokens.",
        published="2026-12-08T20:00:00+00:00",
    )
    if transcript:
        v.transcript = list(SEGMENTS)
        v.transcript_status = "ok"
        v.transcript_lang = "en"
    else:
        v.transcript_status = "disabled"
    for k, val in kw.items():
        setattr(v, k, val)
    return v
