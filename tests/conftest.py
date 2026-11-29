"""Pytest configuration to isolate test database from production database."""
import atexit
import os
import shutil
import tempfile
import pytest

_TEST_DB_DIR = tempfile.mkdtemp(prefix="gsp_pytest_")
TEST_DB_PATH = os.path.join(_TEST_DB_DIR, "test_gsp.db")
os.environ["GSP_DB_PATH"] = TEST_DB_PATH


def _cleanup_test_db_dir():
    shutil.rmtree(_TEST_DB_DIR, ignore_errors=True)


atexit.register(_cleanup_test_db_dir)

import database
database.init_db()

@pytest.fixture(autouse=True)
def clean_test_db():
    database.init_db()
    conn = database.get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM activities")
    c.execute("DELETE FROM accounts")
    c.execute("DELETE FROM account_sync_state")
    c.execute("DELETE FROM oauth_sessions")
    c.execute("DELETE FROM scheduled_posts")
    c.execute("DELETE FROM posting_slots")
    c.execute("DELETE FROM posting_schedule_settings")
    c.execute("DELETE FROM approval_queue")
    c.execute("DELETE FROM approval_activity_log")
    c.execute("DELETE FROM publishing_attempts")
    c.execute("DELETE FROM notifications")
    c.execute("DELETE FROM reply_rate_log")
    c.execute("DELETE FROM leads")
    c.execute("DELETE FROM lead_activity_history")
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('safe_test_mode', 'true')")
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('global_kill_switch', 'false')")
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('scheduler_paused', 'false')")
    conn.commit()
    conn.close()
