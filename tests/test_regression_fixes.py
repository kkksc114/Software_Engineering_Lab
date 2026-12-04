"""Regression tests for the defects fixed from the lab4 analysis."""

import os

import pytest

import auth
import db
import main
import registration
import reports
from models import ServiceError


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(str(tmp_path / "regression.db"))
    db.init_db(connection)
    yield connection
    connection.close()


def test_unknown_account_does_not_crash(conn):
    with pytest.raises(ServiceError, match="账号或密码错误"):
        auth.login(conn, "no_such_user", "123456")


def test_query_logs_uses_bound_parameters(conn):
    admin = auth.login(conn, "admin1", "123456")
    rows = reports.query_logs(conn, admin, "' OR 1=1 --")
    assert rows == []


def test_export_failure_cleans_temp_file(conn, tmp_path):
    organizer = auth.login(conn, "organizer1", "123456")
    with pytest.raises(ServiceError, match="导出失败"):
        reports.export_csv(conn, organizer, 1, str(tmp_path))
    assert not os.path.exists(str(tmp_path) + ".tmp")


def test_ask_int_does_not_eval_expressions(monkeypatch, capsys):
    answers = iter(["__import__('os').getcwd()", "7"])
    monkeypatch.setattr(main, "ask", lambda _prompt: next(answers))
    assert main.ask_int("编号：") == 7
    assert "请输入整数" in capsys.readouterr().out


def test_code_is_still_unique_after_fix(conn):
    first = auth.login(conn, "participant1", "123456")
    second = auth.login(conn, "participant2", "123456")
    _, code1, _ = registration.register(conn, first, 1, 1, "fix-1")
    _, code2, _ = registration.register(conn, second, 1, 1, "fix-2")
    assert code1 != code2
    assert len(code1) == len(code2) == 6
