"""Comprehensive tests for Smart Auto Post Scheduler (Phases 2-7)."""
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
import pytest

import database
import main
import scheduler_service


@pytest.fixture()
def isolated_smart_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_smart_scheduler.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    database.set_setting("safe_test_mode", "true")
    database.set_setting("global_kill_switch", "false")
    database.set_setting("scheduler_paused", "false")
    for ak in ("facebook:test_page", "instagram:test_ig", "youtube:test_yt", "facebook:rec", "facebook:safety", "facebook:default"):
        scheduler_service.save_posting_schedule_settings(ak, publishing_approval_mode="AUTOMATIC")
    return tmp_path


def test_smart_scheduling_modes_and_ist_timezone(isolated_smart_db):
    account_key = "facebook:test_page"
    scheduler_service.save_posting_slots(
        account_key,
        [{"day_of_week": -1, "slot_time": "09:00"}, {"day_of_week": -1, "slot_time": "18:00"}],
    )
    now = datetime(2026, 3, 10, 8, 0, 0)

    # 1. Next Available Slot
    p1, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "next_available", "caption": "Post 1"},
        now=now,
    )
    assert err is None
    assert p1["scheduled_at"] == "2026-03-10T09:00:00"

    # 2. Add After Existing Queue
    p2, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "after_queue", "caption": "Post 2"},
        now=now,
    )
    assert err is None
    assert p2["scheduled_at"] == "2026-03-10T18:00:00"

    # 3. Specific Date/Time with UTC offset converted to Asia/Kolkata (+05:30)
    p3, err = scheduler_service.smart_schedule_post(
        {
            "account_key": account_key,
            "mode": "specific",
            "caption": "Post 3 IST",
            "scheduled_at": "2026-03-11T05:00:00+00:00",
        },
        now=now,
    )
    assert err is None
    assert p3["scheduled_at"] == "2026-03-11T10:30:00"

    # 4. Best Available Time using configured best_times only
    scheduler_service.save_posting_schedule_settings(account_key, best_times=["20:00"])
    p4, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "best_time", "caption": "Best Time Post"},
        now=now,
    )
    assert err is None
    assert p4["scheduled_at"] == "2026-03-10T20:00:00"

    # 5. Immediate mode
    p5, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "immediate", "caption": "Immediate Post"},
        now=now,
    )
    assert err is None
    assert p5["scheduled_at"] == "2026-03-10T08:00:00"
    assert p5["scheduling_mode"] == "immediate"


def test_conflict_detection_interval_and_daily_limit(isolated_smart_db):
    account_key = "instagram:test_ig"
    scheduler_service.save_posting_schedule_settings(
        account_key, min_interval_minutes=60, daily_limit=2
    )

    p1, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "IG 1", "scheduled_at": "2026-03-12T10:00:00"}
    )
    assert err is None

    # Exact slot conflict
    _, err_dup_slot = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "IG 2", "scheduled_at": "2026-03-12T10:00:00"}
    )
    assert err_dup_slot and "Slot conflict" in err_dup_slot

    # Min interval conflict (within 60 min)
    _, err_interval = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "IG 2", "scheduled_at": "2026-03-12T10:30:00"}
    )
    assert err_interval and "Interval conflict" in err_interval

    # Valid second post
    p2, err2 = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "IG 2", "scheduled_at": "2026-03-12T12:00:00"}
    )
    assert err2 is None

    # Daily limit reached (2/day)
    _, err_limit = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "IG 3", "scheduled_at": "2026-03-12T15:00:00"}
    )
    assert err_limit and "Daily limit reached" in err_limit


def test_duplicate_prevention_and_queue_priority_reorder(isolated_smart_db):
    account_key = "youtube:test_yt"
    p1, err = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "Unique Video", "scheduled_at": "2026-03-13T09:00:00"}
    )
    assert err is None

    # Duplicate content blocked
    _, err_dup = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "Unique Video", "scheduled_at": "2026-03-13T18:00:00"}
    )
    assert err_dup and "Duplicate post detected" in err_dup

    p2, err2 = scheduler_service.smart_schedule_post(
        {"account_key": account_key, "mode": "specific", "caption": "Second Video", "scheduled_at": "2026-03-13T18:00:00"}
    )
    assert err2 is None

    # Prioritize p2
    prio, err_p = scheduler_service.prioritize_post(p2["id"])
    assert err_p is None
    assert prio["priority"] == 10
    assert prio["queue_order"] == 0

    # Reorder queue (drag-and-drop) with slot reassignment
    reordered, err_r = scheduler_service.reorder_queue(account_key, [p2["id"], p1["id"]], reassign_slots=True)
    assert err_r is None
    assert reordered[0]["id"] == p2["id"]
    assert reordered[0]["scheduled_at"] == "2026-03-13T09:00:00"
    assert reordered[1]["id"] == p1["id"]
    assert reordered[1]["scheduled_at"] == "2026-03-13T18:00:00"


def test_recurring_schedule_generates_next_occurrence(isolated_smart_db):
    account_key = "facebook:rec"
    p1, err = scheduler_service.smart_schedule_post(
        {
            "account_key": account_key,
            "mode": "recurring",
            "caption": "Weekly Rasi",
            "scheduled_at": "2026-03-10T09:00:00",
            "recurrence_rule": "weekly",
        }
    )
    assert err is None
    res = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 9, 5, 0))
    assert res["processed"] == 1

    posts = scheduler_service.get_scheduled_posts(account_key=account_key)
    assert len(posts) == 2
    assert posts[0]["status"] == "published_safe_mode"
    assert posts[1]["status"] == "scheduled"
    assert posts[1]["scheduled_at"] == "2026-03-17T09:00:00"


def test_emergency_stop_manual_approval_and_pause_resume(isolated_smart_db):
    account_key = "facebook:safety"
    p_app, err = scheduler_service.smart_schedule_post(
        {
            "account_key": account_key,
            "mode": "specific",
            "caption": "Needs Approval",
            "scheduled_at": "2026-03-10T09:00:00",
            "require_manual_approval": True,
        }
    )
    assert err is None
    assert p_app["status"] == "pending_approval"

    # Manual approval blocks publish_post_now
    _, err_pub = scheduler_service.publish_post_now(p_app["id"])
    assert err_pub and "manual approval" in err_pub.lower()

    # Background loop skips pending_approval
    res = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 9, 5, 0))
    assert res["processed"] == 0

    # Emergency Stop blocks all outbound publishing
    database.set_setting("global_kill_switch", "true")
    res_kill = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 9, 5, 0))
    assert res_kill["blocked_by_kill_switch"] is True
    assert res_kill["processed"] == 0

    _, err_kill_now = scheduler_service.publish_post_now(p_app["id"])
    assert err_kill_now and "Emergency Stop" in err_kill_now

    # Clear kill switch, test global pause & resume
    database.set_setting("global_kill_switch", "false")
    scheduler_service.pause_scheduler()
    assert scheduler_service.is_scheduler_paused() is True
    res_paused = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 9, 5, 0))
    assert res_paused["paused"] is True
    scheduler_service.resume_scheduler()
    assert scheduler_service.is_scheduler_paused() is False


def test_scheduler_dashboard_api_endpoints(isolated_smart_db):
    client = TestClient(main.app)
    res = client.post(
        "/api/scheduler/smart-schedule",
        json={"account_key": "facebook:default", "mode": "next_available", "caption": "API Smart Post"},
    )
    assert res.status_code == 200
    post_id = res.json()["post"]["id"]

    dash = client.get("/api/scheduler/dashboard")
    assert dash.status_code == 200
    data = dash.json()
    assert data["timezone"] == "Asia/Kolkata"
    assert data["counts"]["pending_queue"] >= 1
    assert len(data["platform_status"]) >= 3

    prio = client.post(f"/api/scheduler/posts/{post_id}/prioritize")
    assert prio.status_code == 200
    assert prio.json()["post"]["priority"] == 10

    pause = client.post("/api/scheduler/pause", json={"account_key": "facebook:default"})
    assert pause.status_code == 200
    assert pause.json()["paused"] is True

    resume = client.post("/api/scheduler/resume", json={"account_key": "facebook:default"})
    assert resume.status_code == 200
    assert resume.json()["paused"] is False
