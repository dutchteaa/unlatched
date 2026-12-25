"""The password that some apps make up at the first start and print in their log."""

import time

import pytest

from unlatched import sandbox
from unlatched.automatic import find_logins, logins_from_logs

SECRET = "Xk29fjQw81"


@pytest.mark.parametrize(
    ("log", "login"),
    [
        (
            "User 'boss' initialized with randomly generated password: aB3-xyz_9",
            ("boss", "aB3-xyz_9"),
        ),
        (
            "The administrator username is: root\nA temporary password is provided: Xy12345",
            ("root", "Xy12345"),
        ),
        ('level=info msg="created" password="s3cretword"', ("admin", "s3cretword")),
        ("Initial password is hunter22", ("admin", "hunter22")),
        (
            '{"level":"info","username":"owner","initial_password":"Gen-123456"}',
            ("owner", "Gen-123456"),
        ),
        (
            "First boot complete.\n  User: root@example.test\n  Pass: Gen-123456",
            ("root@example.test", "Gen-123456"),
        ),
        ("  Email: owner@example.test\n  Pwd: MySecret99", ("owner@example.test", "MySecret99")),
        ("  Pass: Gen-123456\n  User: root@example.test", ("root@example.test", "Gen-123456")),
        ("Database ready. Admin password: Xk29fjQw81", ("admin", "Xk29fjQw81")),
        ("[db] Created admin user with password: Xk29fjQw81", ("admin", "Xk29fjQw81")),
        (
            "Your password for the very first login, please change it after that: Xk29fjQw81",
            ("admin", "Xk29fjQw81"),
        ),
        # An address or a setting that is off is not a name.
        (f"Login: http://localhost:3000/login\nPassword: {SECRET}", ("admin", SECRET)),
        (f"Password: {SECRET}\nLogin: http://localhost:3000/login", ("admin", SECRET)),
        (f"Login: localhost:3000\nPassword: {SECRET}", ("admin", SECRET)),
        (f"Login: 127.0.0.1\nPassword: {SECRET}", ("admin", SECRET)),
        (f"Email: disabled\nadmin password: {SECRET}", ("admin", SECRET)),
        (f"Anonymous login: disabled\nInitial password: {SECRET}", ("admin", SECRET)),
        # Lines between dashes come from the app itself, and say nothing about another container.
        (f"--- Database ready ---\nAdmin password: {SECRET}", ("admin", SECRET)),
        (f"--- Mail is off ---\nCreated the admin account, password: {SECRET}", ("admin", SECRET)),
        (f"Username: boss\n--------------------\nPassword: {SECRET}", ("boss", SECRET)),
        (f"--------------------\nUsername: boss\nPassword: {SECRET}\n-----", ("boss", SECRET)),
        # A line about a new password is often the one that we need.
        (f"admin password reset to: {SECRET}", ("admin", SECRET)),
        (f"First start: password reset done. New password: {SECRET}", ("admin", SECRET)),
        # The logins of a database or mail don't get in the way.
        (
            f"Admin password: {SECRET}\n"
            "DB_PASS=aaaaaaa1\nSMTP_PASS=aaaaaaa2\nREDIS_PASS=aaaaaaa3\nS3_PASS=aaaaaaa4",
            ("admin", SECRET),
        ),
        (f"DB_USER=notes\nDB_PASS=aaaaaaa1\nAdmin password: {SECRET}", ("admin", SECRET)),
        (f"SMTP login: mailer@example.test\nAdmin password: {SECRET}", ("admin", SECRET)),
        (f"Database password ok. Admin password: {SECRET}", ("admin", SECRET)),
        (f"DB_PASSWORD=aaaaaaa1 ADMIN_PASSWORD={SECRET}", ("admin", SECRET)),
        # Only the text before it tells what a password is for, not the password itself.
        ("Email: me@mail.example.test\nPass: Gen-db-123", ("me@mail.example.test", "Gen-db-123")),
    ],
)
def test_a_password_in_the_log_of_the_app_is_found(log, login):
    assert logins_from_logs(f"starting\n{log}\nlistening on :80") == [login]


@pytest.mark.parametrize(
    "log",
    [
        "listening on port 8080",
        "password: no",
        "Checking passwords table",
        "",
        "pass: 12 tests",
        "bypass: on",
        "bypass: enabled123",
        "Password: (hidden)",
        "Password: <redacted>",
        "Password: [masked]",
        "Password: ********",
        "password reset",
        "password reset: requested",
        "password reset is enabled",
        "DB_USER=notes\nDB_PASS=hunter2hunter2\nready",
        "APP_DB_PASSWORD: hunter2hunter2",
        "MYSQL_ROOT_PASSWORD=hunter2hunter2",
        '{"smtp_password":"hunter2hunter2"}',
        "Database password: hunter2hunter2",
        "The mail password is hunter2hunter2",
        "smtp login: mailer@example.test pass: hunter2hunter2",
    ],
)
def test_other_lines_in_the_log_are_not_a_login(log):
    assert logins_from_logs(log) == []


@pytest.mark.parametrize(
    "line", ["Email: help@example.test", "Login: with your browser", "Email: you@example.test"]
)
def test_the_name_that_we_always_tried_is_still_tried(line):
    # An email address can be the name for the login, but also something else.
    logins = logins_from_logs(f"{line}\nAdmin password: {SECRET}")
    assert ("admin", SECRET) in logins
    # It can also be on the line after the password.
    assert ("admin", SECRET) in logins_from_logs(f"Admin password: {SECRET}\n{line}")
    assert ("admin", SECRET) in logins_from_logs(f"Admin password: {SECRET}\nUser cache started")


def test_an_email_address_is_tried_first_if_it_is_the_last_name():
    log = f"Username: boss\nEmail: boss@example.test\nPassword: {SECRET}"
    assert logins_from_logs(log) == [("boss@example.test", SECRET), ("boss", SECRET)]


def test_other_passwords_do_not_push_out_the_one_of_the_app():
    others = "\n".join(f"KEY{number}_PASS=aaaaaaa{number}" for number in range(6))
    logins = logins_from_logs(f"Admin password: {SECRET}\n{others}")
    assert logins[0] == ("admin", SECRET)
    assert len(logins) == 5


@pytest.fixture
def containers(monkeypatch):
    def set_logs(logs):
        monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [(f"{s}-1", s) for s in logs])
        monkeypatch.setattr(
            sandbox, "container_log", lambda name, lines: logs[name.removesuffix("-1")]
        )

    return set_logs


@pytest.mark.parametrize("name", ["db", "app-db", "postgres16", "mailpit", "redis_1", "MySQL"])
def test_the_login_of_a_database_or_mail_is_left_out(containers, name):
    containers({name: "User: pg\nPassword: dbsecret1", "web": "User: owner\nPass: websecret1"})
    assert find_logins("r", "web") == [("owner", "websecret1")]


def test_a_name_from_another_container_is_not_used(containers):
    containers({"other": "User: alice", "web": "Pass: websecret1"})
    assert find_logins("r", "web") == [("admin", "websecret1")]


def test_the_part_that_we_open_is_never_left_out(containers):
    # Someone can test a mail app, or a web page for a database.
    containers({"mail": f"Admin password: {SECRET}", "worker": f"Admin password: {SECRET}"})
    assert find_logins("r", "mail") == [("admin", SECRET)]


@pytest.mark.parametrize("log", ["Mail password: {}", "mailadmin password: {}", "Mail pass: {}"])
def test_a_mail_app_can_call_its_own_login_a_mail_login(containers, log):
    both = f"{log.format(SECRET)}\nDB_PASSWORD=dbsecret1\nSMTP_PASS=smtpsecret1"
    containers({"mailbox": both})
    assert find_logins("r", "mailbox") == [("admin", SECRET)]
    # In another app, this is the login of its mail server.
    containers({"web": both})
    assert find_logins("r", "web") == []


def test_a_strange_log_is_not_slow():
    started = time.perf_counter()
    for line in ("---" + " " * 900 + "x", "user" + " " * 1900, "_db" * 330, "password:" * 200):
        logins_from_logs("\n".join([line] * 300))
    assert time.perf_counter() - started < 5
