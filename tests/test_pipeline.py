import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from tests.conftest import FIXTURES, SEGMENTS, make_video
from ytdigest import transcripts as tr
from ytdigest.config import Settings
from ytdigest.digest import build_and_deliver, render_markdown, render_telegram_html
from ytdigest.rss import parse_feed, poll_channels
from ytdigest.subscriptions import load_subscriptions, parse_subscriptions
from ytdigest.summarize import make_summarizer, summarize_pending
from ytdigest.summarize.anthropic_llm import AnthropicSummarizer
from ytdigest.summarize.base import SummaryParseError, build_user_prompt, parse_summary_json
from ytdigest.summarize.offline import OfflineSummarizer
from ytdigest.summarize.openai_compat import OpenAICompatSummarizer
from ytdigest.telegram import TelegramNotifier, split_message

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
GOOD_JSON = {
    "tldr": "Attackers stole OAuth tokens via support HAR files.",
    "key_points": ["Tokens taken from HAR uploads", "Rotate tokens", ""],
    "timestamps": [{"t": "1:35", "why": "Entra replay demo"}, {"t": "bogus", "why": "x"}],
    "verdict": "WATCH",
    "verdict_reason": "Directly relevant to identity work.",
}


# --- subscriptions -------------------------------------------------------
def test_takeout_csv_real_format():
    chans = load_subscriptions(FIXTURES / "subscriptions.csv")
    assert [c.channel_id for c in chans] == ["UCaaaaaaaaaaaaaaaaaaaaaa", "UCbbbbbbbbbbbbbbbbbbbbbb"]
    assert chans[1].title == "Fake AI News, Daily"


def test_takeout_csv_translated_header_and_bom():
    text = "﻿ID del canale,URL del canale,Titolo del canale\n" \
           "UCcccccccccccccccccccccc,http://www.youtube.com/channel/UCcccccccccccccccccccccc,Canale\n"
    chans = parse_subscriptions(text)
    assert chans[0].channel_id == "UCcccccccccccccccccccccc"
    assert chans[0].title == "Canale"


def test_takeout_csv_garbage():
    with pytest.raises(ValueError):
        parse_subscriptions("a,b\nfoo,bar\n")
    assert parse_subscriptions("") == []


def test_sync_channels_deactivates_removed(db):
    chans = parse_subscriptions((FIXTURES / "subscriptions.csv").read_text())
    assert db.sync_channels(chans) == (2, 0)
    assert db.sync_channels(chans[:1]) == (0, 1)
    assert len(db.active_channels()) == 1


# --- RSS -----------------------------------------------------------------
def test_parse_feed():
    vids = parse_feed((FIXTURES / "feed.xml").read_text(), "UCaaaaaaaaaaaaaaaaaaaaaa")
    assert [v.video_id for v in vids] == ["vidNEW00001", "vidOLD00001"]
    v = vids[0]
    assert v.title.startswith("Okta breach explained: OAuth tokens & identity")
    assert v.channel_title == "Fake Security Channel"
    assert "OAuth tokens" in v.description
    assert v.published == "2026-12-08T20:00:00+00:00"


def test_poll_marks_old_as_backlog_and_dedupes(db):
    db.sync_channels(load_subscriptions(FIXTURES / "subscriptions.csv"))
    xml = (FIXTURES / "feed.xml").read_text()

    def fake_fetch(cid):
        if cid.startswith("UCb"):
            raise ConnectionError("boom")
        return xml

    st = poll_channels(db, max_age_days=3, fetch=fake_fetch, now=NOW)
    assert st == {"channels": 2, "errors": 1, "new": 1, "backlog": 1}
    assert db.get_video("vidOLD00001").status == "backlog"
    st = poll_channels(db, max_age_days=3, fetch=fake_fetch, now=NOW)
    assert st["new"] == 0 and st["backlog"] == 0
    assert db.stats()["channels_with_errors"] == 1


# --- transcripts ---------------------------------------------------------
class _Snip(SimpleNamespace):
    pass


class _Track:
    def __init__(self, lang, translatable=False):
        self.language_code = lang
        self.is_translatable = translatable

    def fetch(self):
        return [_Snip(start=s, text=t) for s, t in SEGMENTS]

    def translate(self, lang):
        return _Track(lang)


class _List:
    def __init__(self, tracks):
        self.tracks = tracks

    def find_transcript(self, langs):
        for t in self.tracks:
            if t.language_code in langs:
                return t
        raise tr.NoTranscriptFound("vid", langs, self)

    def __iter__(self):
        return iter(self.tracks)


class _Api:
    def __init__(self, result):
        self.result = result

    def list(self, video_id):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_transcript_ok():
    res = tr.fetch_transcript("v", ("en",), api=_Api(_List([_Track("en")])))
    assert res.status == "ok" and res.lang == "en" and len(res.segments) == len(SEGMENTS)


def test_transcript_translates_other_language():
    res = tr.fetch_transcript("v", ("en",), api=_Api(_List([_Track("de", translatable=True)])))
    assert res.status == "ok" and res.lang == "en"


@pytest.mark.parametrize(
    "exc,status",
    [
        (tr.TranscriptsDisabled("v"), "disabled"),
        (tr.VideoUnavailable("v"), "unavailable"),
        (tr.IpBlocked("v"), "blocked"),
        (tr.RequestBlocked("v"), "blocked"),
        (RuntimeError("x"), "error"),
    ],
)
def test_transcript_failures(exc, status):
    assert tr.fetch_transcript("v", ("en",), api=_Api(exc)).status == status


def test_transcript_no_tracks():
    assert tr.fetch_transcript("v", ("en",), api=_Api(_List([]))).status == "none"


def test_fetch_pending_stops_on_block(db):
    for i in range(3):
        db.add_video(make_video(f"vid{i}"))
    calls = []

    def fake(vid, langs):
        calls.append(vid)
        return tr.TranscriptResult("blocked", error="IpBlocked")

    st = tr.fetch_pending_transcripts(db, ("en",), fetch=fake)
    assert st == {"blocked": 1} and len(calls) == 1
    # blocked videos are retried next run
    assert len(db.videos_needing_transcript()) == 3


def test_transcript_text_has_markers():
    text = tr.transcript_to_text(SEGMENTS)
    assert text.startswith("[0:00] Today")
    assert "[1:35]" in text or "[0:50]" in text
    assert tr.format_timestamp(3725) == "1:02:05"


# --- summarisers ---------------------------------------------------------
def test_parse_summary_json_tolerant():
    raw = "Sure!\n```json\n" + json.dumps(GOOD_JSON) + "\n```"
    s = parse_summary_json(raw)
    assert s["verdict"] == "watch"
    assert s["key_points"] == ["Tokens taken from HAR uploads", "Rotate tokens"]
    assert s["timestamps"] == [{"t": "1:35", "seconds": 95, "why": "Entra replay demo"}]
    with pytest.raises(SummaryParseError):
        parse_summary_json("no json here")
    with pytest.raises(SummaryParseError):
        parse_summary_json('{"key_points": []}')


def test_offline_summary_with_transcript():
    s = OfflineSummarizer(Settings().interests).summarize(make_video())
    assert s["tldr"] and s["key_points"] and s["timestamps"]
    assert s["verdict"] in ("watch", "skim")


def test_offline_summary_without_transcript():
    s = OfflineSummarizer("cooking").summarize(make_video(transcript=False, title="Random vlog"))
    assert s["verdict"] == "skip" and s["timestamps"] == []


def test_prompt_cuts_long_transcript():
    v = make_video()
    p = build_user_prompt(v, max_chars=50)
    assert "transcript cut here" in p and "Okta breach" in p


class _FakeMessages:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.kwargs = text, stop, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            stop_reason=self.stop,
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=self.text)],
        )


def test_anthropic_summarizer_mocked():
    msgs = _FakeMessages(json.dumps(GOOD_JSON))
    s = AnthropicSummarizer("k", client=SimpleNamespace(messages=msgs), interests="security")
    out = s.summarize(make_video())
    assert out["verdict"] == "watch"
    assert msgs.kwargs["model"] == "claude-haiku-5-5"
    assert "security" in msgs.kwargs["system"]
    assert "[0:00]" in msgs.kwargs["messages"][0]["content"]


def test_anthropic_refusal():
    s = AnthropicSummarizer("k", client=SimpleNamespace(messages=_FakeMessages("", stop="refusal")))
    with pytest.raises(SummaryParseError):
        s.summarize(make_video())


class _FakeResp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class _FakeSession:
    def __init__(self, payload=None):
        self.payload, self.calls = payload, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url, json, headers))
        return _FakeResp(self.payload)


def test_openai_compat_mocked():
    sess = _FakeSession({"choices": [{"message": {"content": json.dumps(GOOD_JSON)}}]})
    s = OpenAICompatSummarizer("http://ollama:11434/v1/", "qwen2.5:7b", session=sess)
    assert s.summarize(make_video())["verdict"] == "watch"
    url, body, headers = sess.calls[0]
    assert url == "http://ollama:11434/v1/chat/completions"
    assert body["model"] == "qwen2.5:7b" and "Authorization" not in headers


def test_make_summarizer_auto():
    assert make_summarizer(Settings()).name == "offline"
    assert make_summarizer(Settings(llm_base_url="http://x/v1", llm_model="m")).name == "openai:m"
    assert make_summarizer(Settings(anthropic_api_key="k")).name == "anthropic:claude-haiku-5-5"
    with pytest.raises(ValueError):
        make_summarizer(Settings(summarizer="nope"))


def test_settings_repr_hides_secrets():
    s = Settings(anthropic_api_key="SECRET1", telegram_bot_token="SECRET2", llm_api_key="SECRET3")
    assert "SECRET" not in repr(s)


def test_summarize_pending_retries_then_falls_back(db):
    db.add_video(make_video())
    db.set_transcript("vidNEW00001", "ok", lang="en", segments=SEGMENTS)

    class Broken:
        name = "anthropic:x"

        def summarize(self, v):
            raise RuntimeError("API down")

    for _ in range(2):
        assert summarize_pending(db, Broken(), max_attempts=3)["failed"] == 1
    assert summarize_pending(db, Broken(), max_attempts=3)["fallback"] == 1
    v = db.get_video("vidNEW00001")
    assert v.summarizer == "offline(fallback)" and v.summary["tldr"]


# --- digest + telegram ---------------------------------------------------
def _seed(db):
    for vid, verdict in [("w1", "watch"), ("s1", "skim"), ("k1", "skip")]:
        db.add_video(make_video(vid, title=f"Video {vid}"))
        db.set_transcript(vid, "ok", lang="en", segments=SEGMENTS)
        data = dict(GOOD_JSON, verdict=verdict)
        db.set_summary(vid, parse_summary_json(json.dumps(data)), "test")


def test_render_markdown_sections(db):
    _seed(db)
    md = render_markdown(db.undigested(), date(2026, 12, 9))
    assert md.index("## Watch") < md.index("## Skim") < md.index("## Skip")
    assert "watch?v=w1&t=95s" in md
    assert "3 new videos: 1 watch, 1 skim, 1 skip." in md


def test_telegram_html_escapes():
    v = make_video(title="<script> & co")
    v.summary = parse_summary_json(json.dumps(GOOD_JSON))
    html_ = render_telegram_html([v], date(2026, 12, 9))
    assert "&lt;script&gt; &amp; co" in html_ and "<script>" not in html_


def test_split_message():
    text = "\n\n".join("x" * 100 for _ in range(100))
    parts = split_message(text, limit=1000)
    assert all(len(p) <= 1000 for p in parts) and "".join(parts).count("x") == 10000


def test_build_and_deliver_without_telegram(db, tmp_path):
    _seed(db)
    notifier = TelegramNotifier("", "")
    path, n, sent = build_and_deliver(db, tmp_path / "d", notifier, day=date(2026, 12, 9))
    assert n == 3 and not sent and path.read_text(encoding="utf-8").startswith("# YouTube digest")
    assert db.undigested() == [] and db.get_meta("last_digest_day") == "2026-12-09"


class _TgSession:
    def __init__(self, codes):
        self.codes, self.payloads = list(codes), []

    def post(self, url, json=None, timeout=None):
        self.payloads.append(json)
        return SimpleNamespace(status_code=self.codes.pop(0), text="err")


def test_build_and_deliver_telegram_ok(db, tmp_path, monkeypatch):
    monkeypatch.setattr("ytdigest.telegram.time.sleep", lambda s: None)
    _seed(db)
    sess = _TgSession([200])
    path, n, sent = build_and_deliver(db, tmp_path, TelegramNotifier("tok", "42", session=sess), day=date(2026, 12, 9))
    assert sent and sess.payloads[0]["chat_id"] == "42" and sess.payloads[0]["parse_mode"] == "HTML"
    assert db.undigested() == []


def test_build_and_deliver_telegram_fail_keeps_videos(db, tmp_path, monkeypatch):
    monkeypatch.setattr("ytdigest.telegram.time.sleep", lambda s: None)
    _seed(db)
    sess = _TgSession([400, 500])  # HTML rejected, plain retry fails too
    _, n, sent = build_and_deliver(db, tmp_path, TelegramNotifier("tok", "42", session=sess), day=date(2026, 12, 9))
    assert not sent and len(db.undigested()) == 3
    assert "parse_mode" not in sess.payloads[1]
    assert db.get_meta("last_digest_day") is None


def test_cli_status_runs(tmp_path, monkeypatch, capsys):
    from ytdigest.cli import main

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for k in ("ANTHROPIC_API_KEY", "LLM_BASE_URL", "TELEGRAM_BOT_TOKEN", "SUMMARIZER"):
        monkeypatch.setenv(k, "")
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main(["status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summariser"] == "offline" and out["telegram"] == "not configured"


def test_export_import_roundtrip(tmp_path, monkeypatch, capsys):
    from ytdigest.cli import main
    from ytdigest.db import DB

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    d = DB(tmp_path / "ytdigest.sqlite3")
    for i in range(3):
        d.add_video(make_video(f"vid{i}", published=f"2026-12-0{i + 1}T10:00:00+00:00"))
        d.set_transcript(f"vid{i}", "ok", lang="en", segments=SEGMENTS)
    d.close()

    assert main(["export-pending", "--limit", "2"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"inbox": str(tmp_path / "claude-inbox"), "exported": 2, "overflow": 1}
    inbox = tmp_path / "claude-inbox"
    assert sorted(p.name for p in inbox.glob("*.txt")) == ["vid1.txt", "vid2.txt"]  # newest first
    assert "Return ONLY a JSON object" in (inbox / "_instructions.md").read_text(encoding="utf-8")

    (inbox / "vid2.json").write_text(json.dumps(GOOD_JSON), encoding="utf-8")
    (inbox / "vid1.json").write_text("not json", encoding="utf-8")
    assert main(["import-summaries"]) == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["imported"] == 1 and out["errors"][0].startswith("vid1")

    d = DB(tmp_path / "ytdigest.sqlite3")
    assert d.get_video("vid2").summarizer == "claude-scheduled"
    assert d.get_video("vid0").summarizer == "offline(overflow)"
    assert d.get_video("vid1").summary is None
    d.close()


def test_skip_list(tmp_path, db):
    from ytdigest.subscriptions import apply_skip_list, load_skip_list

    f = tmp_path / "skip.txt"
    f.write_text("# comment\nfake security channel\nUCbbbbbbbbbbbbbbbbbbbbbb  # by id\n", encoding="utf-8")
    chans = load_subscriptions(FIXTURES / "subscriptions.csv")
    db.sync_channels(chans)
    db.add_video(make_video())  # belongs to UCaaaa...
    kept = apply_skip_list(chans, load_skip_list(f))
    assert kept == []
    db.sync_channels(kept)
    assert db.get_video("vidNEW00001").status == "skipped"
    assert db.videos_needing_transcript() == []
    assert load_skip_list(tmp_path / "missing.txt") == set()


def test_transcript_throttle_and_cap(db):
    for i in range(5):
        db.add_video(make_video(f"vid{i}", published=f"2026-12-0{i + 1}T10:00:00+00:00"))
    sleeps, calls = [], []

    def fake(vid, langs):
        calls.append(vid)
        return tr.TranscriptResult("ok", lang="en", segments=SEGMENTS)

    st = tr.fetch_pending_transcripts(db, ("en",), fetch=fake, delay=8, max_per_run=3, sleep=sleeps.append)
    assert calls == ["vid4", "vid3", "vid2"]  # newest first
    assert sleeps == [8, 8] and st == {"deferred": 2, "ok": 3}


def test_channel_allow_list(tmp_path):
    from ytdigest.subscriptions import load_channel_list

    subs = load_subscriptions(FIXTURES / "subscriptions.csv")
    f = tmp_path / "channels.txt"
    f.write_text(
        "# bell channels\n"
        "fake security channel\n"
        "https://www.youtube.com/channel/UCdddddddddddddddddddddd  # extra by URL\n"
        "UCeeeeeeeeeeeeeeeeeeeeee  Extra Name\n"
        "Not A Channel\n",
        encoding="utf-8",
    )
    chans, unmatched = load_channel_list(f, subs)
    assert [c.channel_id for c in chans] == [
        "UCaaaaaaaaaaaaaaaaaaaaaa", "UCdddddddddddddddddddddd", "UCeeeeeeeeeeeeeeeeeeeeee"
    ]
    assert chans[0].title == "Fake Security Channel" and chans[2].title == "Extra Name"
    assert unmatched == ["Not A Channel"]


def test_resolve_channel():
    from ytdigest.subscriptions import resolve_channel

    page = ('<meta property="og:title" content="Low Level &amp; Co">'
            '<link rel="canonical" href="https://www.youtube.com/channel/UCffffffffffffffffffffff">')
    seen = []
    cid, title = resolve_channel("@LowLevel", get=lambda u: seen.append(u) or page)
    assert (cid, title) == ("UCffffffffffffffffffffff", "Low Level & Co")
    assert seen == ["https://www.youtube.com/@LowLevel"]
    assert resolve_channel("UCffffffffffffffffffffff")[0] == "UCffffffffffffffffffffff"
    with pytest.raises(ValueError):
        resolve_channel("@nobody", get=lambda u: "<html></html>")


class _Exec:
    def __init__(self, r):
        self.r = r

    def execute(self):
        return self.r


def test_youtube_wrapper_paginates_and_finds():
    from ytdigest.youtube_api import YouTube

    pages = [
        {"items": [{"id": "PL1", "snippet": {"title": "must"}, "contentDetails": {"itemCount": 3}}], "nextPageToken": "t"},
        {"items": [{"id": "PL2", "snippet": {"title": "Later"}, "contentDetails": {"itemCount": 0}}]},
    ]
    calls = []

    class Playlists:
        def list(self, **kw):
            calls.append(kw)
            return _Exec(pages[len(calls) - 1])

    yt = YouTube(SimpleNamespace(playlists=lambda: Playlists()))
    assert yt.find_playlist(" LATER ")["id"] == "PL2"
    assert calls[1]["pageToken"] == "t"


def test_youtube_auth_requires_signin(tmp_path):
    from ytdigest.youtube_api import YouTubeAuthError, load_credentials

    with pytest.raises(YouTubeAuthError):
        load_credentials(tmp_path)


def test_takeout_playlist_csv_formats():
    from ytdigest.triage import parse_takeout_playlist_csv

    new = "Video ID,Playlist Video Creation Timestamp\nabcdefghijk,2025-01-01T00:00:00+00:00\nZZZZZZZZZZZ,2025-01-02\nabcdefghijk,dup\n"
    old = "Playlist Id,Channel Id,Time Created\nWL,UCx,2020\n\nVideo Id,Time Added\nabc-def_123,2020-01-01 00:00:00 UTC\n"
    assert parse_takeout_playlist_csv(new) == ["abcdefghijk", "ZZZZZZZZZZZ"]
    assert parse_takeout_playlist_csv(old) == ["abc-def_123"]


class _FakeYT:
    def find_playlist(self, title):
        return {"id": "PLmust", "title": "Must"} if title.lower() == "must" else None

    def playlist_items(self, pid):
        return [
            {"item_id": "it1", "video_id": "tri00000001", "title": "Saved talk", "description": "d",
             "channel_id": "UCx", "channel_title": "Some Channel", "published": "2025-05-01T00:00:00Z"},
            {"item_id": "it2", "video_id": "tri00000002", "title": "Deleted video", "description": "",
             "channel_id": "", "channel_title": "", "published": ""},
        ]

    def video_details(self, ids):
        return [{"video_id": i, "title": f"WL {i}", "channel_title": "C", "published": "2024-01-01T00:00:00Z"}
                for i in ids if i != "gone0000000"]


def test_triage_import_and_digest(db, tmp_path):
    from ytdigest.triage import import_from_api, import_from_takeout

    assert import_from_api(db, _FakeYT(), "must") == {"items": 2, "queued": 1, "unavailable": 1}
    assert import_from_api(db, _FakeYT(), "must")["queued"] == 0  # idempotent
    csv_file = tmp_path / "wl.csv"
    csv_file.write_text("Video ID,Playlist Video Creation Timestamp\nwl000000001,x\ngone0000000,x\ntri00000001,x\n")
    st = import_from_takeout(db, _FakeYT(), csv_file, "Watch later")
    assert st == {"items": 3, "queued": 1, "unavailable": 1}
    assert db.playlists_of("tri00000001") == ["Must", "Watch later"]

    # new uploads come before triage in the transcript queue
    db.add_video(make_video("new00000001", published="2020-01-01T00:00:00+00:00"))
    order = []
    tr.fetch_pending_transcripts(db, ("en",), fetch=lambda v, l: order.append(v) or tr.TranscriptResult("ok", "en", SEGMENTS))
    assert order[0] == "new00000001" and set(order[1:]) == {"tri00000001", "wl000000001"}

    for vid, verdict in [("tri00000001", "watch"), ("wl000000001", "skip"), ("new00000001", "skim")]:
        db.set_summary(vid, parse_summary_json(json.dumps(dict(GOOD_JSON, verdict=verdict))), "t")
    path, n, _ = build_and_deliver(db, tmp_path / "d", None, day=date(2026, 12, 10))
    md = path.read_text(encoding="utf-8")
    assert n == 3 and "# Backlog triage" in md and "## Keep (worth watching)" in md
    assert "in Must, Watch later" in md and md.index("## Skim") < md.index("# Backlog triage")
    assert db.triage_undigested() == [] and db.undigested() == []


class _PlaylistYT:
    def __init__(self):
        self.lists = {"PLmust": [{"item_id": "itX", "video_id": "vidNEW00001", "title": "t"}], "PLlater": []}
        self.added, self.removed = [], []

    def find_playlist(self, title):
        return {"must": {"id": "PLmust", "title": "Must"}, "later": {"id": "PLlater", "title": "Later"}}.get(title.lower())

    def create_playlist(self, title):
        raise AssertionError("should not create")

    def add_to_playlist(self, pid, vid):
        self.added.append((pid, vid))
        return f"item-{vid}"

    def playlist_items(self, pid):
        return self.lists[pid]

    def remove_item(self, item_id):
        self.removed.append(item_id)


def test_bot_buttons_and_commands(db):
    from ytdigest.bot import PlaylistActions, handle_callback, handle_text

    db.add_video(make_video())
    yt = _PlaylistYT()
    actions = PlaylistActions(db, yt)
    f = lambda: actions  # noqa: E731
    assert handle_callback("l|vidNEW00001", f).startswith("Added to Later: Okta breach")
    assert handle_callback("l|vidNEW00001", f).startswith("Already in Later")
    assert yt.added == [("PLlater", "vidNEW00001")]
    # remove looks the item up via the API when not recorded locally
    assert handle_callback("r|vidNEW00001", f).startswith("Removed from Must")
    assert yt.removed == ["itX"]
    # text commands: title words and links
    assert handle_text("must okta breach", db, f).startswith("Added to Must: Okta")
    assert handle_text("later https://youtu.be/abcdefghijk?si=x", db, f) == "Added to Later: abcdefghijk"
    assert "No video found" in handle_text("must zebra unicorn", db, f)
    assert "Commands" in handle_text("hello there", db, f)


def test_bot_ignores_other_chats(db):
    from ytdigest.bot import _dispatch

    sent = []
    notifier = SimpleNamespace(chat_id="42", reply=sent.append, answer_callback=lambda i, t: sent.append(t))
    boom = lambda: (_ for _ in ()).throw(AssertionError("must not act"))  # noqa: E731
    _dispatch({"message": {"chat": {"id": 999}, "text": "must x"}}, db, notifier, boom)
    _dispatch({"callback_query": {"id": "c", "data": "m|x", "message": {"chat": {"id": 999}}}}, db, notifier, boom)
    assert sent == []
    _dispatch({"message": {"chat": {"id": 42}, "text": "help"}}, db, notifier, boom)
    assert "Commands" in sent[0]


def test_bot_auth_error_is_friendly(db):
    from ytdigest.bot import _dispatch
    from ytdigest.youtube_api import YouTubeAuthError

    sent = []
    notifier = SimpleNamespace(chat_id="42", reply=sent.append, answer_callback=lambda i, t: None)

    def expired():
        raise YouTubeAuthError("x")

    _dispatch({"callback_query": {"id": "c", "data": "m|abcdefghijk", "message": {"chat": {"id": 42}}}}, db, notifier, expired)
    assert "yt-auth" in sent[0]


def test_keyboards_and_keepers(db):
    from ytdigest.bot import PlaylistActions, apply_triage_keepers, digest_keyboards
    from ytdigest.triage import import_from_api

    import_from_api(db, _FakeYT(), "must")  # tri00000001 in Must
    v = make_video("wl000000009", title="Keeper")
    db.add_triage_video(v, "Watch later", None, None)
    db.set_summary("wl000000009", parse_summary_json(json.dumps(dict(GOOD_JSON, verdict="watch"))), "t")
    db.set_summary("tri00000001", parse_summary_json(json.dumps(dict(GOOD_JSON, verdict="skip"))), "t")
    yt = _PlaylistYT()
    done = apply_triage_keepers(db, PlaylistActions(db, yt))
    assert done == ["Added to Later: Keeper"] and yt.added == [("PLlater", "wl000000009")]
    assert apply_triage_keepers(db, PlaylistActions(db, yt)) == []  # not twice
    kb = digest_keyboards([], db.triage_undigested(), db)
    assert len(kb) == 1 and kb[0][1][0][0]["callback_data"] == "r|tri00000001"


@pytest.mark.parametrize("scope, buttons, copied", [
    (("new",), ["m|new00000001", "l|new00000001"], []),  # daily run: buttons, backlog untouched
    (("triage",), [], [("PLlater", "wl000000009")]),  # backlog run: keepers copied to Later
])
def test_digest_buttons_per_scope(db, tmp_path, monkeypatch, scope, buttons, copied):
    from ytdigest import cli
    from ytdigest.bot import PlaylistActions

    db.add_video(make_video("new00000001", title="Fresh upload"))
    db.add_triage_video(make_video("wl000000009", title="Keeper"), "Watch later", None, None)
    for vid in ("new00000001", "wl000000009"):
        db.set_summary(vid, parse_summary_json(json.dumps(GOOD_JSON)), "t")
    db.scope = scope
    yt, sent = _PlaylistYT(), []
    notifier = SimpleNamespace(
        configured=True, send_message=lambda text: True,
        send_keyboard=lambda text, rows: sent.extend(b["callback_data"] for row in rows for b in row),
    )
    monkeypatch.setattr(cli, "TelegramNotifier", lambda token, chat: notifier)
    monkeypatch.setattr(cli, "_playlist_actions", lambda db_, s_: PlaylistActions(db_, yt))
    s = SimpleNamespace(telegram_bot_token="t", telegram_chat_id="42", must_playlist="Must", digests_dir=tmp_path)
    args = SimpleNamespace(no_telegram=False, dry_run=False, print=False)
    assert cli.cmd_digest(db, s, args) == 0
    assert sent == buttons and yt.added == copied


def test_stalled_new_videos_give_up_but_triage_waits(db):
    old = "2026-12-01T00:00:00+00:00"
    db.add_video(make_video("stalled0001"))
    db.add_triage_video(make_video("triage00001"), "Must", "PLm", "it")
    db.add_video(make_video("fresh000001"))
    db.conn.execute("UPDATE videos SET discovered_at=? WHERE video_id IN ('stalled0001','triage00001')", (old,))
    db.set_transcript("stalled0001", "blocked", error="IpBlocked")
    calls = []
    st = tr.fetch_pending_transcripts(
        db, ("en",), fetch=lambda v, l: calls.append(v) or tr.TranscriptResult("blocked", error="IpBlocked"),
        give_up_hours=24,
    )
    assert st["gave_up"] == 1 and st["blocked"] == 1
    assert db.get_video("stalled0001").transcript_status == "unavailable"
    assert calls == ["fresh000001"]  # stalled one is no longer retried; block stops the round
    assert [v.video_id for v in db.videos_needing_summary()] == ["stalled0001"]  # summarised from title/description
    assert db.get_video("triage00001").transcript_status is None  # backlog keeps waiting


def test_daily_and_backlog_are_separate(db, tmp_path):
    from ytdigest.digest import build_and_deliver

    db.add_video(make_video("new00000001", title="Fresh upload"))
    db.add_triage_video(make_video("tri00000009", title="Old saved"), "Must", "PLm", "it")
    good = parse_summary_json(json.dumps(GOOD_JSON))

    db.scope = ("new",)  # the daily run
    assert [v.video_id for v in db.videos_needing_transcript()] == ["new00000001"]
    for vid in ("new00000001", "tri00000009"):
        db.set_transcript(vid, "ok", lang="en", segments=SEGMENTS)
        db.set_summary(vid, good, "t")
    path, n, _ = build_and_deliver(db, tmp_path, None, day=date(2026, 12, 11))
    assert n == 1 and path.name == "2026-12-11.md" and "Old saved" not in path.read_text(encoding="utf-8")
    assert db.get_meta("last_digest_day") == "2026-12-11"

    db.scope = ("triage",)  # the manual backlog run
    assert db.videos_needing_transcript() == []
    path, n, _ = build_and_deliver(db, tmp_path, None, day=date(2026, 12, 12))
    assert n == 1 and path.name == "backlog-2026-12-12.md" and "Old saved" in path.read_text(encoding="utf-8")
    assert db.get_meta("last_digest_day") == "2026-12-11"  # daily schedule untouched
