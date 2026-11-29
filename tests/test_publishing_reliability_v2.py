from datetime import datetime
import pytest

import database
import scheduler_service


@pytest.fixture()
def isolated_rel_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_rel.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    scheduler_service.save_posting_schedule_settings("facebook:p1", publishing_approval_mode="AUTOMATIC")
    return tmp_path


def test_error_classification_and_retry_backoff_and_exhaustion(isolated_rel_db, monkeypatch):
    database.set_setting("safe_test_mode", "false")
    scheduler_service.schedule_multichannel_batch(
        accounts=[{"account_key": "facebook:p1", "platform": "facebook"}],
        category="Weekly Rasi Palan",
        items=[{"original_filename": "aries.mp4", "media_path": "/tmp/aries.mp4", "file_size_bytes": 100, "video_id": "v_rel_1"}],
        start_from=datetime(2026, 1, 1, 8, 0, 0),
    )

    # Simulate transient network error -> retry_waiting with next_retry_at
    monkeypatch.setattr(
        scheduler_service.PLATFORM_ADAPTERS["facebook"],
        "publish",
        lambda post, safe_mode=True: {"success": False, "status": "failed", "error": "Connection timeout"},
    )
    scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 1, 2, 12, 0, 0))
    p = scheduler_service.get_scheduled_posts()[0]
    assert p["status"] == "retry_waiting"
    assert p["error_category"] == "network_error"
    assert p["attempt_count"] == 1
    assert p["next_retry_at"] is not None

    # Simulate auth_expired -> auth_required (no retry)
    monkeypatch.setattr(
        scheduler_service.PLATFORM_ADAPTERS["facebook"],
        "publish",
        lambda post, safe_mode=True: {"success": False, "status": "failed", "error": "Session has expired (code 190)"},
    )
    scheduler_service.retry_scheduled_post(p["id"])
    scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 1, 2, 13, 0, 0))
    p2 = scheduler_service.get_scheduled_posts()[0]
    assert p2["status"] == "auth_required"
    assert p2["error_category"] == "auth_expired"


def test_restart_recovery_and_cancelled_protection(isolated_rel_db):
    scheduler_service.schedule_multichannel_batch(
        accounts=[
            {"account_key": "facebook:p1", "platform": "facebook"},
            {"account_key": "instagram:i1", "platform": "instagram"},
            {"account_key": "youtube:y1", "platform": "youtube"},
        ],
        category="Weekly Rasi Palan",
        items=[{"original_filename": "taurus.mp4", "media_path": "/tmp/taurus.mp4", "file_size_bytes": 100, "video_id": "v_rec_1"}],
        start_from=datetime(2026, 1, 1, 8, 0, 0),
    )
    posts = {p["platform"]: p for p in scheduler_service.get_scheduled_posts()}

    conn = database.get_connection()
    conn.execute("UPDATE scheduled_posts SET status = 'uploading' WHERE id = ?", (posts["facebook"]["id"],))
    conn.execute("UPDATE scheduled_posts SET status = 'cancelled' WHERE id = ?", (posts["instagram"]["id"],))
    conn.execute("UPDATE scheduled_posts SET status = 'published_safe_mode' WHERE id = ?", (posts["youtube"]["id"],))
    conn.commit()
    conn.close()

    rec = scheduler_service.recover_interrupted_jobs(now=datetime(2026, 1, 2, 10, 0, 0))
    assert rec["recovered"] == 1

    after = {p["platform"]: p for p in scheduler_service.get_scheduled_posts()}
    assert after["facebook"]["status"] == "retry_waiting"
    assert after["instagram"]["status"] == "cancelled"
    assert after["youtube"]["status"] == "published_safe_mode"


def test_atomic_publish_post_now_claim_and_uncertain_outcome(isolated_rel_db, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    database.set_setting("global_kill_switch", "false")
    database.set_setting("safe_test_mode", "false")

    p1, _ = scheduler_service.create_publishing_post({
        "account_key": "facebook:p1",
        "platform": "facebook",
        "status": "scheduled",
        "caption": "Atomic Claim Test",
    })
    pid = p1["id"]

    entered = threading.Event()
    release = threading.Event()
    calls = []

    class SlowAdapter:
        def publish(self, post, safe_mode=True):
            calls.append(post["id"])
            entered.set()
            release.wait(timeout=5)
            return {"success": True, "status": "published", "external_post_id": f"fb_{post['id']}", "permalink": "https://fb.local/ok"}

    monkeypatch.setattr(scheduler_service, "get_platform_adapter", lambda plat: SlowAdapter())
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(scheduler_service.publish_post_now, pid)
        assert entered.wait(timeout=3)
        f2 = ex.submit(scheduler_service.publish_post_now, pid)
        r2, e2 = f2.result(timeout=3)
        assert r2 is None and "publishing" in e2.lower()
        release.set()
        r1, e1 = f1.result(timeout=3)
        assert e1 is None and r1["status"] == "published"
        assert calls == [pid]

    # Uncertain timeout must stay 'publishing' and block re-claim
    p2, _ = scheduler_service.create_publishing_post({
        "account_key": "facebook:p1",
        "platform": "facebook",
        "status": "scheduled",
        "caption": "Uncertain Timeout Test",
    })
    class UncertainAdapter:
        def publish(self, post, safe_mode=True):
            return {"success": False, "status": "failed", "error": "Facebook upload outcome uncertain: timeout"}

    monkeypatch.setattr(scheduler_service, "get_platform_adapter", lambda plat: UncertainAdapter())
    ru, eu = scheduler_service.publish_post_now(p2["id"])
    assert ru is None and "uncertain" in eu.lower()
    ru2, eu2 = scheduler_service.publish_post_now(p2["id"])
    assert ru2 is None and "publishing" in eu2.lower()


def test_resolve_media_path_isolation_and_security(tmp_path):
    import os
    import temp_media_service

    root = os.path.realpath(str(tmp_path / "media_storage"))
    ap = os.path.join(root, "auto_post", "b1")
    os.makedirs(ap, exist_ok=True)
    clip = os.path.join(ap, "clip.mp4")
    with open(clip, "wb") as f:
        f.write(b"123")

    expected = os.path.realpath(clip)
    assert temp_media_service.resolve_media_path(clip, allowed_root=root) == expected
    assert temp_media_service.resolve_media_path(r"D:\GAI\GSP\media_storage\auto_post\b1\clip.mp4", allowed_root=root) == expected
    assert temp_media_service.resolve_media_path("media_storage/auto_post/b1/clip.mp4", allowed_root=root) == expected
    assert temp_media_service.resolve_media_path(r"..\clip.mp4", allowed_root=root) is None
    assert temp_media_service.resolve_media_path(os.path.join(root, "..", "outside.mp4"), allowed_root=root) is None
    assert temp_media_service.resolve_media_path(r"C:\Windows\System32\drivers\etc\hosts", allowed_root=root) is None
