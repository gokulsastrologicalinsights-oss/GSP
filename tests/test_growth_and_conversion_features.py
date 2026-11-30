"""Comprehensive tests for GSP growth, conversion, quota-cap, and watched-folder features."""
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import database
import main
import nlp_detector
import reply_suggester
import scheduler_service


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_growth.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    return tmp_path


def test_fb_and_ig_auto_cta_first_comment(isolated_db, monkeypatch):
    vid = isolated_db / "mesham.mp4"
    vid.write_bytes(b"\x00" * 1024)
    database.set_setting("safe_test_mode", "false")

    fb_calls = []

    def mock_fb_post(url, data=None, files=None, timeout=None):
        fb_calls.append((url, data))
        resp = MagicMock(status_code=200, text='{"id": "fb_vid_1"}')
        resp.json.return_value = {"id": "fb_vid_1"}
        return resp

    with patch("facebook_service.FacebookService.get_connected_page", return_value={"account_id": "page_1"}), \
         patch("facebook_service.FacebookService.get_page_token", return_value="fb_tok"), \
         patch("temp_media_service.resolve_media_path", return_value=str(vid)), \
         patch("requests.post", side_effect=mock_fb_post):
        fb_res = scheduler_service.get_platform_adapter("facebook").publish(
            {"id": 1, "account_key": "facebook:page_1", "media_path": str(vid), "caption": "Test"},
            safe_mode=False,
        )
    assert fb_res["success"] is True
    assert any("/fb_vid_1/comments" in u and "wa.me/919444559071" in (d or {}).get("message", "") for u, d in fb_calls)

    ig_calls = []

    def mock_ig_post(url, data=None, timeout=None):
        ig_calls.append((url, data))
        if url.endswith("/media"):
            r = MagicMock(status_code=200, text='{"id": "cont_1"}')
            r.json.return_value = {"id": "cont_1"}
            return r
        if url.endswith("/media_publish"):
            r = MagicMock(status_code=200, text='{"id": "ig_media_1"}')
            r.json.return_value = {"id": "ig_media_1"}
            return r
        r = MagicMock(status_code=200, text='{"id": "ig_cmt_1"}')
        r.json.return_value = {"id": "ig_cmt_1"}
        return r

    def mock_ig_get(url, params=None, timeout=None):
        if "cont_1" in url:
            r = MagicMock(status_code=200)
            r.json.return_value = {"status_code": "FINISHED"}
            return r
        r = MagicMock(status_code=200)
        r.json.return_value = {"permalink": "https://www.instagram.com/reel/abc/"}
        return r

    database.set_setting("public_media_base_url", "https://media.example.com")
    with patch("instagram_service.InstagramService.get_connected_account", return_value={"account_id": "ig_1"}), \
         patch("instagram_service.InstagramService.get_account_token", return_value="ig_tok"), \
         patch("temp_media_service.resolve_media_path", return_value=str(vid)), \
         patch("requests.post", side_effect=mock_ig_post), \
         patch("requests.get", side_effect=mock_ig_get):
        ig_res = scheduler_service.get_platform_adapter("instagram").publish(
            {"id": 2, "account_key": "instagram:ig_1", "media_path": str(vid), "public_media_url": "https://media.example.com/reel.mp4", "caption": "IG Test"},
            safe_mode=False,
        )
    assert ig_res["success"] is True
    assert any("/ig_media_1/comments" in u and "wa.me/919444559071" in (d or {}).get("message", "") for u, d in ig_calls)


def test_rasi_detection_lead_capture_and_reply_suggestion(isolated_db):
    hit = nlp_detector.detect_rasi_mention("sir vanakkam naan mithunam rasi")
    assert hit == {"tamil": "மிதுனம்", "english": "Gemini"}

    sug = reply_suggester.generate_three_level_suggestions(
        comment_text="sir vanakkam naan mithunam rasi consultation fee?",
        commenter_name="Karthik",
    )
    assert "மிதுனம்" in sug["short"]
    assert "wa.me/919444559071" in sug["medium"]

    lead = database.capture_lead_from_comment(
        platform="youtube",
        account_id="yt_1",
        comment_id="cmt_rasi_1",
        author_name="Karthik",
        comment_text="sir vanakkam naan mithunam rasi",
        detected_language="tanglish",
        detected_intent="astrology_consultation",
        rasi_label="மிதுனம் (Gemini)",
    )
    assert lead is not None
    assert "மிதுனம்" in lead["enquiry_category"]
    # Duplicate comment_id should not create a second lead
    dup = database.capture_lead_from_comment(
        platform="youtube",
        account_id="yt_1",
        comment_id="cmt_rasi_1",
        author_name="Karthik",
        comment_text="sir vanakkam naan mithunam rasi",
        detected_language="tanglish",
        detected_intent="astrology_consultation",
        rasi_label="மிதுனம் (Gemini)",
    )
    assert dup is None


def test_youtube_daily_quota_cap_spreads_12_videos(isolated_db):
    start = datetime(2026, 12, 10, 6, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    slots = scheduler_service._compute_next_available_slots("youtube:default", 12, start_from=start)
    assert len(slots) == 12
    by_day = {}
    for ts in slots:
        day = ts[:10]
        by_day[day] = by_day.get(day, 0) + 1
    assert all(cnt <= 5 for cnt in by_day.values()), f"Exceeded 5/day YouTube cap: {by_day}"


def test_varied_caption_hooks_and_watched_folder_scanner(isolated_db):
    cap1 = scheduler_service.generate_caption_and_hashtags(1, "Weekly Rasi Palan")
    cap2 = scheduler_service.generate_caption_and_hashtags(2, "Weekly Rasi Palan")
    assert "wa.me/919444559071" in cap1["caption"]
    assert cap1["caption"].splitlines()[0] != cap2["caption"].splitlines()[0]

    watch_dir = isolated_db / "weekly_drop"
    watch_dir.mkdir()
    (watch_dir / "Mesham.mp4").write_bytes(b"\x00" * 512)
    (watch_dir / "Kanni.mp4").write_bytes(b"\x00" * 512)
    (watch_dir / "notes.txt").write_text("ignore")

    client = TestClient(main.app)
    res = client.post("/api/auto-post/scan-folder", json={"folder_path": str(watch_dir)})
    assert res.status_code == 200
    data = res.json()
    assert data["count"] == 2
    assert [it["zodiac_english"] for it in data["items"]] == ["Aries", "Virgo"]
