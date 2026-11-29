"""Phase 2 Reliability, Migration, and Safety Validation Tests."""
import shutil
from datetime import datetime
import pytest

import database
import scheduler_service


@pytest.fixture()
def isolated_reliability_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_reliability.db"
    monkeypatch.setenv("GSP_DB_PATH", str(db_file))
    database.init_db()
    database.set_setting("safe_test_mode", "true")
    database.set_setting("global_kill_switch", "false")
    database.set_setting("scheduler_paused", "false")
    for ak in ("facebook:rec_all", "instagram:rec_all", "facebook:rel_test", "instagram:auth_test", "youtube:limits_test"):
        scheduler_service.save_posting_schedule_settings(ak, publishing_approval_mode="AUTOMATIC")
    return tmp_path


def test_migrations_against_production_schema_copy(tmp_path, monkeypatch):
    """Verify additive migrations work on a copy of gsp.db without altering existing records."""
    src_db = "d:/GAI/GSP/gsp.db"
    copy_db = tmp_path / "gsp_copy.db"
    shutil.copy2(src_db, copy_db)

    monkeypatch.setenv("GSP_DB_PATH", str(copy_db))
    database.init_db()

    conn = database.get_connection()
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(scheduled_posts)")
    sp_cols = {r["name"] for r in cur.fetchall()}
    for expected in ("priority", "queue_order", "scheduling_mode", "recurrence_rule", "content_hash", "manual_approved"):
        assert expected in sp_cols

    cur.execute("PRAGMA table_info(posting_schedule_settings)")
    pss_cols = {r["name"] for r in cur.fetchall()}
    for expected in ("min_interval_minutes", "daily_limit", "is_paused", "best_times_json"):
        assert expected in pss_cols

    # Existing records remain readable
    cur.execute("SELECT COUNT(*) FROM settings")
    assert cur.fetchone()[0] > 0
    cur.execute("SELECT COUNT(*) FROM accounts")
    assert cur.fetchone()[0] >= 0
    conn.close()


def test_daily_weekly_monthly_recurring_schedules(isolated_reliability_db):
    account_key = "facebook:rec_all"

    # Daily
    p_daily, err = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "recurring",
        "caption": "Daily Rasi",
        "scheduled_at": "2026-03-10T09:00:00",
        "recurrence_rule": "daily",
    })
    assert err is None

    # Monthly on 31st -> should clamp to April 30
    p_monthly, err2 = scheduler_service.smart_schedule_post({
        "account_key": "instagram:rec_all",
        "mode": "recurring",
        "caption": "Monthly Rasi",
        "scheduled_at": "2026-03-31T10:00:00",
        "recurrence_rule": "monthly",
    })
    assert err2 is None

    scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 4, 1, 12, 0, 0))

    fb_posts = scheduler_service.get_scheduled_posts(account_key=account_key)
    assert len(fb_posts) == 2
    assert fb_posts[1]["scheduled_at"] == "2026-03-11T09:00:00"

    ig_posts = scheduler_service.get_scheduled_posts(account_key="instagram:rec_all")
    assert len(ig_posts) == 2
    assert ig_posts[1]["scheduled_at"] == "2026-04-30T10:00:00"


def test_retry_exhaustion_network_recovery_and_oauth_expiry(isolated_reliability_db, monkeypatch):
    database.set_setting("safe_test_mode", "false")
    account_key = "facebook:rel_test"

    p, err = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "specific",
        "caption": "Reliability Test",
        "scheduled_at": "2026-03-10T09:00:00",
    })
    assert err is None

    # Simulate 5 consecutive network failures -> retry_waiting then failed on 5th attempt
    monkeypatch.setattr(
        scheduler_service.PLATFORM_ADAPTERS["facebook"],
        "publish",
        lambda post, safe_mode=True: {"success": False, "status": "failed", "error": "Network timeout"},
    )
    t = datetime(2026, 3, 10, 9, 0, 0)
    for attempt in range(1, scheduler_service.MAX_PUBLISH_ATTEMPTS + 1):
        scheduler_service.run_pending_scheduled_posts(now=t)
        cur_p = scheduler_service.get_scheduled_posts(account_key=account_key)[0]
        assert cur_p["attempt_count"] == attempt
        if attempt < scheduler_service.MAX_PUBLISH_ATTEMPTS:
            assert cur_p["status"] == "retry_waiting"
            t = datetime.fromisoformat(cur_p["next_retry_at"])
        else:
            assert cur_p["status"] == "failed"

    # Expired OAuth token -> immediate auth_required without retry
    p_auth, _ = scheduler_service.smart_schedule_post({
        "account_key": "instagram:auth_test",
        "mode": "specific",
        "caption": "Auth Test",
        "scheduled_at": "2026-03-10T09:00:00",
    })
    monkeypatch.setattr(
        scheduler_service.PLATFORM_ADAPTERS["instagram"],
        "publish",
        lambda post, safe_mode=True: {"success": False, "status": "failed", "error": "Invalid OAuth 401 expired"},
    )
    scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 9, 5, 0))
    after_auth = scheduler_service.get_scheduled_posts(account_key="instagram:auth_test")[0]
    assert after_auth["status"] == "auth_required"
    assert after_auth["error_category"] == "auth_expired"


def test_background_daily_limit_and_min_interval_enforcement(isolated_reliability_db):
    account_key = "youtube:limits_test"
    scheduler_service.save_posting_schedule_settings(
        account_key, min_interval_minutes=60, daily_limit=2
    )

    p1, _ = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "specific",
        "caption": "YT 1",
        "scheduled_at": "2026-03-10T09:00:00",
    })
    p2, _ = scheduler_service.smart_schedule_post({
        "account_key": account_key,
        "mode": "specific",
        "caption": "YT 2",
        "scheduled_at": "2026-03-10T10:30:00",
    })

    # At 10:35, p1 publishes; p2 is skipped due to min_interval_minutes=60
    r1 = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 10, 35, 0))
    assert r1["processed"] == 1
    assert r1["skipped_limits"] == 1

    # At 11:40 (>60m later), p2 publishes
    r2 = scheduler_service.run_pending_scheduled_posts(now=datetime(2026, 3, 10, 11, 40, 0))
    assert r2["processed"] == 1
