"""Top-down integration test across registration, check-in and reporting."""

import pytest

import auth
import checkin
import db
import events
import notifications
import registration
import reports
from models import CHECKED_IN, REGISTERED, ServiceError, WAIT_PROMOTED


@pytest.fixture
def system(tmp_path):
    conn = db.connect(str(tmp_path / "integration.db"))
    db.init_db(conn)
    users = {
        "participant1": auth.login(conn, "participant1", "123456"),
        "participant2": auth.login(conn, "participant2", "123456"),
        "organizer1": auth.login(conn, "organizer1", "123456"),
        "checker1": auth.login(conn, "checker1", "123456"),
        "admin1": auth.login(conn, "admin1", "123456"),
    }
    yield conn, users
    conn.close()


def test_full_ticketing_workflow(system):
    """报名 -> 检票 -> 统计/导出 -> 候补递补 -> 管理员审查。"""
    conn, users = system

    first, first_code, _ = registration.register(
        conn, users["participant1"], 1, 1, "it-1"
    )
    second, second_code, _ = registration.register(
        conn, users["participant2"], 1, 1, "it-2"
    )
    assert first["state"] == second["state"] == REGISTERED

    third_id = db.add_user(conn, "participant3", "李三", "123456", "参与者")
    third = conn.execute("SELECT * FROM users WHERE id = ?", (third_id,)).fetchone()
    with pytest.raises(ServiceError, match="名额已满"):
        registration.register(conn, third, 1, 1, "it-3")

    assert checkin.check_in(conn, users["checker1"], first_code) == "签到成功"
    assert checkin.check_in(conn, users["checker1"], first_code) == "该凭证已签到"
    assert checkin.check_in(conn, users["checker1"], second_code) == "签到成功"

    rows = reports.event_registrations(
        conn, users["organizer1"], 1, state=CHECKED_IN
    )
    assert len(rows) == 2

    stats = reports.event_stats(conn, users["organizer1"], 1)
    assert stats[0]["checked"] == 2
    assert stats[0]["rate"] == "100%"

    csv_path = str(conn.execute("PRAGMA database_list").fetchone()[2]) + ".csv"
    assert reports.export_csv(conn, users["organizer1"], 1, csv_path) == 2

    events_by_state, regs_by_state, _users_by_role, checkins = (
        reports.platform_summary(conn, users["admin1"])
    )
    assert checkins == 2
    assert any(row["state"] == CHECKED_IN for row in regs_by_state)

    logs = reports.query_logs(conn, users["admin1"], "核验凭证")
    assert logs

    notifications.retry_failed(conn, users["admin1"])
    assert reports.failed_notifications(conn, users["admin1"]) == []


def test_waitlist_promotion_integration(system):
    """满额 -> 候补 -> 取消 -> 自动递补 -> 新凭证可检票。"""
    conn, users = system
    first, _, _ = registration.register(conn, users["participant1"], 1, 1, "wl-1")
    registration.register(conn, users["participant2"], 1, 1, "wl-2")

    third_id = db.add_user(conn, "participant3", "李三", "123456", "参与者")
    third = conn.execute("SELECT * FROM users WHERE id = ?", (third_id,)).fetchone()
    waitlist_id, position, _ = registration.join_waitlist(conn, third, 1, 1)
    assert position == 1

    promoted = registration.cancel_registration(
        conn, users["participant1"], first["id"]
    )
    assert promoted["user_id"] == third_id
    state = conn.execute(
        "SELECT state FROM waitlist WHERE id = ?", (waitlist_id,)
    ).fetchone()[0]
    assert state == WAIT_PROMOTED
    assert checkin.check_in(conn, users["checker1"], promoted["code"]) == "签到成功"
