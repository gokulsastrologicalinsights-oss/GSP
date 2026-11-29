"""Isolated tests for Account-Level Manual Approval Enforcement across all publishing paths."""
from datetime import datetime
from fastapi.testclient import TestClient
import pytest

import database
import main
import scheduler_service


@pytest.fixture()
def isolated_approval_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_approval.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    database.set_setting("safe_test_mode", "true")
    database.set_setting("global_kill_switch", "false")
    database.set_setting("scheduler_paused", "false")
    return tmp_path


def test_manual_approval_decoupled_from_comment_reply_mode(isolated_approval_db):
    """Comment reply_mode=AUTOMATIC_REPLY must NOT grant post publishing approval."""
    account_key = "facebook:manual_page"
    scheduler_service.save_posting_schedule_settings(
        account_key, publishing_approval_mode="MANUAL_APPROVAL"
    )
    # Even if account_sync_state has AUTOMATIC_REPLY for comments, post publishing stays MANUAL_APPROVAL
    conn = database.get_connection()
    conn.execute(
        "INSERT INTO account_sync_state (platform, account_id, reply_mode) VALUES ('facebook', 'manual_page', 'AUTOMATIC_REPLY')"
    )
    conn.commit()
    conn.close()

    assert scheduler_service.get_account_publishing_approval_mode(account_key) == "MANUAL_APPROVAL"

    p, err = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "immediate",
        "caption": "Immediate should still require approval",
    })
    assert err is None
    assert p["status"] == "pending_approval"
    assert p["manual_approved"] == 0

    # Background engine cannot publish it
    res = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 12, 0, 0))
    assert res["processed"] == 0

    # Publish Now cannot bypass approval
    _, err_now = scheduler_service.publish_post_now(p["id"])
    assert err_now and "manual approval" in err_now.lower()


def test_batch_and_multichannel_enforce_manual_approval(isolated_approval_db):
    fb_acc = "facebook:manual_fb"
    ig_acc = "instagram:auto_ig"
    scheduler_service.save_posting_schedule_settings(fb_acc, publishing_approval_mode="MANUAL_APPROVAL")
    scheduler_service.save_posting_schedule_settings(ig_acc, publishing_approval_mode="AUTOMATIC")

    # schedule_batch on MANUAL_APPROVAL account
    b_res = scheduler_service.schedule_batch(
        account_key=fb_acc,
        platform="facebook",
        category="Weekly Rasi Palan",
        items=[{"original_filename": "Aries.mp4", "media_path": "/tmp/aries.mp4", "file_size_bytes": 100}],
        start_from=datetime(2026, 3, 10, 8, 0, 0),
    )
    assert b_res["posts"][0]["status"] == "pending_approval"

    # schedule_multichannel_batch across mixed accounts
    mc_res = scheduler_service.schedule_multichannel_batch(
        accounts=[
            {"account_key": fb_acc, "platform": "facebook"},
            {"account_key": ig_acc, "platform": "instagram"},
        ],
        category="Weekly Rasi Palan",
        items=[{"original_filename": "Taurus.mp4", "media_path": "/tmp/taurus.mp4", "file_size_bytes": 100, "video_id": "v_mix_1"}],
        start_from=datetime(2026, 3, 11, 8, 0, 0),
    )
    by_plat = {p["platform"]: p for p in mc_res["posts"]}
    assert by_plat["facebook"]["status"] == "pending_approval"
    assert by_plat["instagram"]["status"] == "scheduled"

    # Only the AUTOMATIC instagram post runs
    run_res = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 12, 12, 0, 0))
    assert run_res["processed"] == 1


def test_defense_in_depth_retry_reorder_prioritize_and_recurring(isolated_approval_db):
    account_key = "youtube:manual_yt"
    scheduler_service.save_posting_schedule_settings(account_key, publishing_approval_mode="MANUAL_APPROVAL")

    p1, _ = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "recurring",
        "caption": "Recurring Manual",
        "scheduled_at": "2026-03-10T09:00:00",
        "recurrence_rule": "weekly",
    })
    p2, _ = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "specific",
        "caption": "Second Manual",
        "scheduled_at": "2026-03-10T18:00:00",
    })
    assert p1["status"] == "pending_approval"
    assert p2["status"] == "pending_approval"

    # Prioritize & reorder cannot bypass approval
    prio, _ = scheduler_service.prioritize_post(p2["id"])
    assert prio["status"] == "pending_approval"
    assert prio["manual_approved"] == 0

    reordered, _ = scheduler_service.reorder_queue(account_key, [p2["id"], p1["id"]], reassign_slots=True)
    assert all(p["status"] == "pending_approval" and p["manual_approved"] == 0 for p in reordered)

    # update_scheduled_post cannot bypass approval
    _, err_upd = scheduler_service.update_scheduled_post(p1["id"], {"status": "scheduled"})
    assert err_upd and "manual approval" in err_upd.lower()

    # Defense-in-depth: even if DB row is forced to 'scheduled' or 'retry_waiting' without manual_approved=1, engine blocks it
    conn = database.get_connection()
    conn.execute("UPDATE scheduled_posts SET status = 'scheduled' WHERE id = ?", (p2["id"],))
    conn.commit()
    conn.close()
    run_blocked = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 19, 0, 0))
    assert run_blocked["processed"] == 0
    assert run_blocked["skipped_approval"] == 1

    # Retry on failed unapproved post resets to pending_approval, not scheduled
    conn = database.get_connection()
    conn.execute("UPDATE scheduled_posts SET status = 'failed' WHERE id = ?", (p2["id"],))
    conn.commit()
    conn.close()
    retried, _ = scheduler_service.retry_scheduled_post(p2["id"])
    assert retried["status"] == "pending_approval"

    # Explicit approval via API allows publishing, and recurring child remains pending_approval
    client = TestClient(main.app)
    app_res = client.post(f"/api/scheduler/posts/{p1['id']}/approve")
    assert app_res.status_code == 200
    assert app_res.json()["post"]["status"] == "scheduled"
    assert app_res.json()["post"]["manual_approved"] == 1

    # Emergency Stop still blocks even approved post
    database.set_setting("global_kill_switch", "true")
    kill_run = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 19, 0, 0))
    assert kill_run["blocked_by_kill_switch"] is True
    assert kill_run["processed"] == 0
    database.set_setting("global_kill_switch", "false")

    # Now approved p1 publishes, and its next weekly occurrence retains pending_approval
    ok_run = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 19, 0, 0))
    assert ok_run["processed"] == 1

    all_posts = scheduler_service.get_scheduled_posts(account_key=account_key)
    child_posts = [x for x in all_posts if x.get("recurrence_parent_id") == p1["id"]]
    assert len(child_posts) == 1
    assert child_posts[0]["status"] == "pending_approval"
    assert child_posts[0]["manual_approved"] == 0


def test_default_is_manual_approval_and_migration_backfills_safely(tmp_path, monkeypatch):
    """New accounts and legacy pre-column settings rows default to MANUAL_APPROVAL; explicit AUTOMATIC is preserved."""
    import sqlite3
    db_file = tmp_path / "legacy_migration.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("""
        CREATE TABLE posting_schedule_settings (
            account_key TEXT PRIMARY KEY,
            timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            weekly_goal INTEGER NOT NULL DEFAULT 14,
            enabled_days TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("INSERT INTO posting_schedule_settings (account_key, weekly_goal) VALUES ('facebook:legacy', 20)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()

    # Legacy row without column gets MANUAL_APPROVAL; new account without row gets MANUAL_APPROVAL
    assert scheduler_service.get_account_publishing_approval_mode("facebook:legacy") == "MANUAL_APPROVAL"
    assert scheduler_service.get_account_publishing_approval_mode("instagram:brand_new") == "MANUAL_APPROVAL"

    # Explicit AUTOMATIC via API persists across reload and partial updates, and survives re-init_db()
    client = TestClient(main.app)
    r1 = client.post("/api/auto-post/schedule-settings", json={
        "account_key": "facebook:legacy",
        "publishing_approval_mode": "AUTOMATIC",
    })
    assert r1.status_code == 200
    assert r1.json()["publishing_approval_mode"] == "AUTOMATIC"

    r2 = client.post("/api/auto-post/schedule-settings", json={
        "account_key": "facebook:legacy",
        "weekly_goal": 25,
    })
    assert r2.status_code == 200
    assert r2.json()["publishing_approval_mode"] == "AUTOMATIC"

    database.init_db()
    r3 = client.get("/api/auto-post/schedule-settings?account_key=facebook:legacy")
    assert r3.status_code == 200
    assert r3.json()["publishing_approval_mode"] == "AUTOMATIC"
