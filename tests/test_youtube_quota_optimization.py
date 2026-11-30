"""Isolated tests for YouTube API Quota Optimization, Pagination, Cooldown & Recovery."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
import pytest

import database
from youtube_service import YouTubeService


@pytest.fixture()
def isolated_yt_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_yt_quota.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    database.set_setting("safe_test_mode", "false")
    database.set_setting("global_kill_switch", "false")
    database.set_setting("yt_comment_sync_enabled", "true")
    database.set_setting("yt_auto_reply_enabled", "false")
    YouTubeService.connect_account(
        account_id="UC_test_channel",
        account_name="Test Channel",
        access_token="ya29.test_token",
        refresh_token="1//test_refresh",
    )
    return tmp_path


def _thread_item(cid, vid, text, pub_at, author="Viewer", author_cid="UC_v1"):
    return {
        "id": f"th_{cid}",
        "snippet": {
            "videoId": vid,
            "topLevelComment": {
                "id": cid,
                "snippet": {
                    "authorDisplayName": author,
                    "authorChannelId": {"value": author_cid},
                    "textOriginal": text,
                    "publishedAt": pub_at,
                },
            },
        },
    }


def test_channel_level_pagination_and_incremental_cutoff(isolated_yt_db):
    page1 = MagicMock()
    page1.json.return_value = {
        "nextPageToken": "PAGE_2",
        "items": [
            _thread_item("c_new_2", "v1", "Super video!", "2026-11-28T10:00:00Z"),
        ],
    }
    page2 = MagicMock()
    page2.json.return_value = {
        "items": [
            _thread_item("c_new_1", "v2", "Great explanation!", "2026-11-28T09:00:00Z"),
        ],
    }

    with patch("youtube_service.requests.get", side_effect=[page1, page2]) as mock_get:
        res = YouTubeService.sync_youtube_comments(force=True, now=datetime(2026, 11, 28, 12, 0, 0))

    assert res["success"] is True
    assert res["processed_count"] == 2
    assert mock_get.call_count == 2
    assert "allThreadsRelatedToChannelId" in mock_get.call_args_list[0][1]["params"]
    assert YouTubeService.get_quota_status(now=datetime(2026, 11, 28, 12, 0, 0))["quota_used_today"] == 2

    # Second sync with same comments -> incremental cutoff stops after 1 page, 0 duplicates
    page_repeat = MagicMock()
    page_repeat.json.return_value = {
        "nextPageToken": "PAGE_2",
        "items": [_thread_item("c_new_2", "v1", "Super video!", "2026-11-28T10:00:00Z")],
    }
    with patch("youtube_service.requests.get", return_value=page_repeat) as mock_get2:
        res2 = YouTubeService.sync_youtube_comments(force=True, now=datetime(2026, 11, 28, 12, 20, 0))
    assert res2["success"] is True
    assert res2["processed_count"] == 0
    mock_get2.assert_called_once()


def test_independent_sync_and_reply_controls(isolated_yt_db):
    # Sync ON, Reply OFF -> fetches comments into review_required without sending replies
    page = MagicMock()
    page.json.return_value = {
        "items": [_thread_item("c_ind_1", "v1", "Awesome!", "2026-11-28T10:00:00Z")]
    }
    with patch("youtube_service.requests.get", return_value=page), \
         patch("youtube_service.requests.post") as mock_post:
        res = YouTubeService.sync_youtube_comments(force=True, now=datetime(2026, 11, 28, 12, 0, 0))
    assert res["success"] is True
    assert res["processed_count"] == 1
    assert res["details"][0]["status"] == "review_required"
    mock_post.assert_not_called()

    # Turning Sync OFF preserves existing comments and skips API call
    database.set_setting("yt_comment_sync_enabled", "false")
    with patch("youtube_service.requests.get") as mock_get_off:
        res_off = YouTubeService.sync_youtube_comments(force=True, now=datetime(2026, 11, 28, 12, 30, 0))
    assert res_off["skipped"] is True
    assert res_off["reason"] == "sync_disabled"
    mock_get_off.assert_not_called()

    conn = database.get_connection()
    cnt = conn.execute("SELECT COUNT(*) FROM activities WHERE comment_id = 'c_ind_1'").fetchone()[0]
    conn.close()
    assert cnt == 1


def test_quota_exhaustion_cooldown_recovery_and_manual_reply_preservation(isolated_yt_db):
    # Seed a pending manual reply in activities + approval_queue
    conn = database.get_connection()
    conn.execute(
        """
        INSERT INTO activities (platform, account_id, post_id, comment_id, author_name, comment_text, status)
        VALUES ('youtube', 'UC_test_channel', 'v1', 'c_man_1', 'Fan1', 'Nice video', 'review_required')
        """
    )
    conn.execute(
        """
        INSERT INTO approval_queue (platform, account_id, comment_id, commenter_name, comment_text, status)
        VALUES ('youtube', 'UC_test_channel', 'c_man_1', 'Fan1', 'Nice video', 'pending')
        """
    )
    conn.commit()
    conn.close()

    # Reply hits 403 quotaExceeded -> formatted human error, quota_blocked, pending item preserved
    quota_err_resp = MagicMock()
    quota_err_resp.json.return_value = {
        "error": {
            "code": 403,
            "message": "Quota exceeded",
            "errors": [{"domain": "youtube.quota", "reason": "quotaExceeded"}],
        }
    }
    with patch("youtube_service.requests.post", return_value=quota_err_resp):
        reply_res = database.send_inbox_reply("youtube", "c_man_1", "Thank you!", selected_level="custom")

    assert reply_res["success"] is False
    assert reply_res["quota_blocked"] is True
    assert reply_res["status"] == "quota_blocked"
    assert "YouTube API quota exhausted" in reply_res["error"]

    # Subsequent manual reply attempt is blocked immediately without calling requests.post
    with patch("youtube_service.requests.post") as mock_post_blocked:
        reply_res2 = database.send_inbox_reply("youtube", "c_man_1", "Thank you!", selected_level="custom")
    mock_post_blocked.assert_not_called()
    assert reply_res2["quota_blocked"] is True

    # Approval queue item remains preserved as 'pending'
    conn = database.get_connection()
    aq_status = conn.execute("SELECT status FROM approval_queue WHERE comment_id = 'c_man_1'").fetchone()["status"]
    conn.close()
    assert aq_status == "pending"

    # Automatic recovery after PT midnight rollover (2 days later)
    from datetime import timedelta
    future_dt = datetime.now() + timedelta(days=2)
    qs_recovered = YouTubeService.get_quota_status(now=future_dt)
    assert qs_recovered["quota_exhausted"] is False
    assert qs_recovered["quota_used_today"] == 0
    assert qs_recovered["manual_replies_available"] is True
