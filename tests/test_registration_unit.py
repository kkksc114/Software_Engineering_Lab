"""Unit tests for the registration and waitlist sub-function."""

import pytest

import auth
import checkin
import db
import events
import notifications
import registration
from models import (
    ABSENT,
    CHECKED_IN,
    EVENT_CANCELLED_REG,
    REGISTERED,
    ROLE_CHECKER,
    ROLE_PARTICIPANT,
    WAIT_EXPIRED,
    WAIT_PROMOTED,
    WAIT_WAITING,
    ServiceError,
    now_text,
)


class Env:
    """A fresh database with the demo fixtures logged in."""

    def __init__(self, path):
        self.conn = db.connect(str(path))
        db.init_db(self.conn)
        self.participant = auth.login(self.conn, "participant1", "123456")
        self.participant2 = auth.login(self.conn, "participant2", "123456")
        self.organizer = auth.login(self.conn, "organizer1", "123456")
        self.checker = auth.login(self.conn, "checker1", "123456")
        self.admin = auth.login(self.conn, "admin1", "123456")

    def add_participant(self, account):
        user_id = db.add_user(self.conn, account, account, "123456", ROLE_PARTICIPANT)
        return self.conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()

    def add_checker(self, account):
        user_id = db.add_user(self.conn, account, account, "123456", ROLE_CHECKER)
        return self.conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()

    def register(self, user, session_id=1, ticket_id=1, request_id=None):
        row, code, message = registration.register(
            self.conn, user, session_id, ticket_id, request_id
        )
        return row, code, message

    def fill_session(self):
        self.register(self.participant, request_id="fill-1")
        self.register(self.participant2, request_id="fill-2")

    def state_of(self, registration_id):
        return self.conn.execute(
            "SELECT state FROM registrations WHERE id = ?", (registration_id,)
        ).fetchone()["state"]

    def waitlist_state(self, waitlist_id):
        return self.conn.execute(
            "SELECT state FROM waitlist WHERE id = ?", (waitlist_id,)
        ).fetchone()["state"]

    def close(self):
        self.conn.close()


@pytest.fixture
def env(tmp_path):
    database = Env(tmp_path / "ticket.db")
    yield database
    database.close()


def test_register_success(env):
    row, code, message = env.register(env.participant, request_id="ok-1")
    assert message == "报名成功"
    assert row["state"] == REGISTERED
    assert row["user_id"] == env.participant["id"]
    assert len(code) == 6
    credential = env.conn.execute(
        "SELECT code FROM credentials WHERE registration_id = ?", (row["id"],)
    ).fetchone()
    assert credential["code"] == code
    notice = env.conn.execute(
        "SELECT status FROM notifications WHERE registration_id = ?", (row["id"],)
    ).fetchone()
    assert notice["status"] == notifications.SENT


def test_register_requires_participant_role(env):
    with pytest.raises(ServiceError, match="参与者"):
        env.register(env.organizer)


def test_register_rejects_ticket_from_other_session(env):
    env.conn.execute(
        "INSERT INTO sessions (event_id, title, start_time, end_time, capacity)"
        " VALUES (1, '第二场', '2099-01-01 10:00:00', '2099-01-01 12:00:00', 5)"
    )
    other_ticket = env.conn.execute(
        "INSERT INTO ticket_types (session_id, name, capacity)"
        " VALUES (2, '普通票', 5)"
    ).lastrowid
    with pytest.raises(ServiceError, match="票种不属于"):
        env.register(env.participant, session_id=1, ticket_id=other_ticket)


def test_register_rejects_unpublished_event(env):
    env.conn.execute("UPDATE events SET state = '草稿' WHERE id = 1")
    with pytest.raises(ServiceError, match="未发布"):
        env.register(env.participant)


def test_register_rejects_after_deadline(env):
    env.conn.execute(
        "UPDATE events SET deadline = '2000-01-01 00:00:00' WHERE id = 1"
    )
    with pytest.raises(ServiceError, match="截止"):
        env.register(env.participant)


def test_register_rejects_ended_session(env):
    env.conn.execute(
        "UPDATE sessions SET end_time = '2000-01-01 00:00:00' WHERE id = 1"
    )
    with pytest.raises(ServiceError, match="已结束"):
        env.register(env.participant)


def test_register_is_idempotent_for_same_request(env):
    first, code, _ = env.register(env.participant, request_id="same")
    again, same_code, message = env.register(env.participant, request_id="same")
    assert first["id"] == again["id"]
    assert code == same_code
    assert "重复请求" in message
    total = env.conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
    assert total == 1


def test_register_rejects_request_owned_by_another_user(env):
    env.register(env.participant, request_id="shared")
    with pytest.raises(ServiceError, match="其他用户"):
        env.register(env.participant2, request_id="shared")


def test_register_rejects_duplicate_active_registration(env):
    env.register(env.participant, request_id="once")
    with pytest.raises(ServiceError, match="只能有一条"):
        env.register(env.participant, request_id="twice")


def test_register_rejects_full_ticket(env):
    ticket_id = env.conn.execute(
        "INSERT INTO ticket_types (session_id, name, capacity) VALUES (1, 'VIP', 1)"
    ).lastrowid
    env.register(env.participant, ticket_id=ticket_id, request_id="vip-1")
    with pytest.raises(ServiceError, match="名额已满"):
        env.register(env.participant2, ticket_id=ticket_id, request_id="vip-2")


def test_register_rejects_full_session(env):
    env.fill_session()
    third = env.add_participant("participant3")
    with pytest.raises(ServiceError, match="名额已满"):
        env.register(third, request_id="third")


def test_new_code_retries_and_then_fails(env, monkeypatch):
    env.register(env.participant, request_id="holder")
    registration_id = env.conn.execute(
        "SELECT id FROM registrations LIMIT 1"
    ).fetchone()[0]
    env.conn.execute("DELETE FROM credentials")
    env.conn.execute(
        "INSERT INTO credentials (registration_id, code, issued_at) VALUES (?, ?, ?)",
        (registration_id, "AAAAAA", now_text()),
    )
    monkeypatch.setattr(registration.secrets, "choice", lambda _alphabet: "A")
    with pytest.raises(ServiceError, match="凭证生成失败"):
        registration._new_code(env.conn)


def test_code_for_missing_registration_returns_empty(env):
    assert registration._code_for(env.conn, 9999) == ""


def test_join_waitlist_success_and_position(env):
    env.fill_session()
    third = env.add_participant("participant3")
    fourth = env.add_participant("participant4")
    waitlist_id, position, message = registration.join_waitlist(
        env.conn, third, 1, 1
    )
    assert message == "候补登记成功"
    assert position == 1
    _, second_position, _ = registration.join_waitlist(env.conn, fourth, 1, 1)
    assert second_position == 2
    assert env.waitlist_state(waitlist_id) == WAIT_WAITING
    notice = env.conn.execute(
        "SELECT kind, status FROM notifications WHERE user_id = ? AND kind = '候补登记成功'",
        (third["id"],),
    ).fetchone()
    assert notice["status"] == notifications.SENT


def test_join_waitlist_requires_participant_role(env):
    with pytest.raises(ServiceError, match="参与者"):
        registration.join_waitlist(env.conn, env.organizer, 1, 1)


def test_join_waitlist_rejects_ticket_mismatch(env):
    env.conn.execute(
        "INSERT INTO sessions (event_id, title, start_time, end_time, capacity)"
        " VALUES (1, '第二场', '2099-01-01 10:00:00', '2099-01-01 12:00:00', 5)"
    )
    other_ticket = env.conn.execute(
        "INSERT INTO ticket_types (session_id, name, capacity)"
        " VALUES (2, '普通票', 5)"
    ).lastrowid
    with pytest.raises(ServiceError, match="票种不属于"):
        registration.join_waitlist(env.conn, env.participant, 1, other_ticket)


def test_join_waitlist_rejects_unpublished_event(env):
    env.conn.execute("UPDATE events SET state = '草稿' WHERE id = 1")
    with pytest.raises(ServiceError, match="未发布"):
        registration.join_waitlist(env.conn, env.participant, 1, 1)


def test_join_waitlist_rejects_after_deadline(env):
    env.conn.execute(
        "UPDATE events SET deadline = '2000-01-01 00:00:00' WHERE id = 1"
    )
    with pytest.raises(ServiceError, match="截止"):
        registration.join_waitlist(env.conn, env.participant, 1, 1)


def test_join_waitlist_rejects_active_registration(env):
    env.register(env.participant, request_id="active")
    with pytest.raises(ServiceError, match="已有有效报名"):
        registration.join_waitlist(env.conn, env.participant, 1, 1)


def test_join_waitlist_returns_existing_position(env):
    env.fill_session()
    third = env.add_participant("participant3")
    first_id, _, _ = registration.join_waitlist(env.conn, third, 1, 1)
    again_id, position, message = registration.join_waitlist(env.conn, third, 1, 1)
    assert first_id == again_id
    assert position == 1
    assert message == "已在候补队列中"


def test_join_waitlist_rejects_when_seat_available(env):
    with pytest.raises(ServiceError, match="仍有名额"):
        registration.join_waitlist(env.conn, env.participant, 1, 1)


def test_cancel_promotes_first_waiter(env):
    first, _, _ = env.register(env.participant, request_id="seed-1")
    env.register(env.participant2, request_id="seed-2")
    third = env.add_participant("participant3")
    waitlist_id, _, _ = registration.join_waitlist(env.conn, third, 1, 1)
    promoted = registration.cancel_registration(
        env.conn, env.participant, first["id"]
    )
    assert promoted["user_id"] == third["id"]
    assert len(promoted["code"]) == 6
    assert env.state_of(first["id"]) == "已取消"
    assert env.waitlist_state(waitlist_id) == WAIT_PROMOTED
    new_registration = env.conn.execute(
        "SELECT state FROM registrations WHERE id = ?", (promoted["registration_id"],)
    ).fetchone()
    assert new_registration["state"] == REGISTERED
    notice = env.conn.execute(
        "SELECT status FROM notifications WHERE registration_id = ?",
        (promoted["registration_id"],),
    ).fetchone()
    assert notice["status"] == notifications.SENT


def test_cancel_after_deadline_expires_waitlist(env):
    first, _, _ = env.register(env.participant, request_id="late-1")
    env.register(env.participant2, request_id="late-2")
    third = env.add_participant("participant3")
    waitlist_id, _, _ = registration.join_waitlist(env.conn, third, 1, 1)
    env.conn.execute(
        "UPDATE events SET deadline = '2000-01-01 00:00:00' WHERE id = 1"
    )
    promoted = registration.cancel_registration(
        env.conn, env.participant, first["id"]
    )
    assert promoted is None
    assert env.waitlist_state(waitlist_id) == WAIT_EXPIRED


def test_cancel_rejects_missing_registration(env):
    with pytest.raises(ServiceError, match="不存在"):
        registration.cancel_registration(env.conn, env.participant, 9999)


def test_cancel_rejects_other_users_registration(env):
    row, _, _ = env.register(env.participant, request_id="owner")
    with pytest.raises(ServiceError, match="本人"):
        registration.cancel_registration(env.conn, env.participant2, row["id"])


def test_cancel_rejects_checked_in_registration(env):
    row, code, _ = env.register(env.participant, request_id="checked")
    checkin.check_in(env.conn, env.checker, code)
    with pytest.raises(ServiceError, match="只有已报名"):
        registration.cancel_registration(env.conn, env.participant, row["id"])


def test_cancel_rejects_unpublished_event(env):
    row, _, _ = env.register(env.participant, request_id="cancel-event")
    env.conn.execute("UPDATE events SET state = '待审核' WHERE id = 1")
    with pytest.raises(ServiceError, match="状态不允许"):
        registration.cancel_registration(env.conn, env.participant, row["id"])


def test_promote_skips_waiting_user_with_active_registration(env):
    first, _, _ = env.register(env.participant, request_id="dup-1")
    third = env.add_participant("participant3")
    env.conn.execute(
        "INSERT INTO registrations"
        " (request_id, user_id, session_id, ticket_type_id, state, registered_at)"
        " VALUES ('manual', ?, 1, 1, ?, ?)",
        (third["id"], REGISTERED, now_text()),
    )
    waitlist_id = env.conn.execute(
        "INSERT INTO waitlist (user_id, session_id, ticket_type_id, state, created_at)"
        " VALUES (?, 1, 1, ?, ?)",
        (third["id"], WAIT_WAITING, now_text()),
    ).lastrowid
    promoted = registration.cancel_registration(
        env.conn, env.participant, first["id"]
    )
    assert promoted is None
    assert env.waitlist_state(waitlist_id) == WAIT_EXPIRED


def test_my_registrations_returns_joined_rows(env):
    row, code, _ = env.register(env.participant, request_id="mine")
    rows = registration.my_registrations(env.conn, env.participant)
    assert len(rows) == 1
    assert rows[0]["title"] == "城市音乐节"
    assert rows[0]["session_title"] == "周六夜场"
    assert rows[0]["ticket_name"] == "普通票"
    assert rows[0]["code"] == code


def test_state_counts_and_checked_in_count(env):
    first, code, _ = env.register(env.participant, request_id="count-1")
    env.register(env.participant2, request_id="count-2")
    checkin.check_in(env.conn, env.checker, code)
    counts = registration.state_counts(env.conn, 1)
    assert counts[CHECKED_IN] == 1
    assert counts[REGISTERED] == 1
    assert registration.checked_in_count(env.conn, 1) == 1


def test_cancel_event_keeps_checked_in_and_cancels_rest(env):
    first, code, _ = env.register(env.participant, request_id="evt-1")
    second, _, _ = env.register(env.participant2, request_id="evt-2")
    checkin.check_in(env.conn, env.checker, code)
    events.cancel_event(env.conn, env.organizer, 1)
    assert env.state_of(first["id"]) == CHECKED_IN
    assert env.state_of(second["id"]) == EVENT_CANCELLED_REG
