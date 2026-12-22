import base64
from collections.abc import Callable
from datetime import UTC, datetime
from ipaddress import IPv4Address

import pytest
from psycopg import AsyncConnection
from pydantic import BaseModel, ValidationError

from attenborough.db import queries
from attenborough.ingest import (
    AUTHORS,
    MAX_RECORDED_XMLRPC_LOGINS,
    MAX_STORED_TEXT,
    TARPIT_FREE_ATTEMPTS,
    TARPIT_MAX_DELAY_MS,
    TARPIT_STEP_MS,
    Credentials,
    DecoyHit,
    InstallAttempt,
    LoginAttempt,
    XmlrpcLogins,
    account_password,
    author_password,
    record_login,
    report_xmlrpc_logins,
    tarpit_delay_ms,
)

# The parametrized argument: a function building one report.
REPORT = "report"
CHOSEN = "chosen"
LOGIN_PATH = "/wp-login.php"
INSTALL_PATH = "/wp-admin/install.php"
# Any character, repeated past a limit.
FILLER = "x"
TOO_LONG = FILLER * (16 * 1024 + 1)
TOO_MANY_HEADERS = {str(i): "" for i in range(2001)}
# Bodies travel as base64.
TOO_BIG_BODY = base64.b64encode(bytes(1024 * 1024 + 1)).decode()
# Credentials are parsed from a body, so they share its limit.
TOO_LONG_CREDENTIAL = FILLER * (1024 * 1024 + 1)
# An address from TEST-NET-1 (RFC 5737), never a real visitor.
TEST_IP = "192.0.2.1"
# The project's own LAN, where an admin testing the decoy comes from (is_public_address).
PRIVATE_IP = "192.168.20.1"
XMLRPC_PATH = "/xmlrpc.php"
AUTHOR = "axespinner"


def hit(
    *,
    method: str = "GET",
    path: str = LOGIN_PATH,
    query: str | None = None,
    headers: dict[str, str] | None = None,
    body: str = "",
    status_code: int = 200,
) -> DecoyHit:
    return DecoyHit.model_validate(
        {
            "method": method,
            "path": path,
            "query": query,
            "headers": headers or {},
            "body": body,
            "status_code": status_code,
            "banned": False,
            "rule_id": None,
        }
    )


def login(
    *, path: str = LOGIN_PATH, username: str = "", password: str = ""
) -> LoginAttempt:
    return LoginAttempt(path=path, username=username, password=password)


def install(
    *,
    path: str = INSTALL_PATH,
    site_title: str = "",
    username: str = "admin",
    email: str = "owner@example.net",
    password: str = "",
) -> InstallAttempt:
    return InstallAttempt(
        path=path,
        site_title=site_title,
        username=username,
        email=email,
        password=password,
    )


def xmlrpc_logins(*, attempts: int = 1) -> XmlrpcLogins:
    return XmlrpcLogins(
        path=XMLRPC_PATH,
        attempts=[Credentials(username="", password="")] * attempts,
    )


@pytest.mark.parametrize(REPORT, [hit, login, install, xmlrpc_logins])
def test_ingest_accepts_valid_reports(report: Callable[[], BaseModel]):
    _ = report()


# Everything the decoy app reports is attacker-controlled, so every field is bounded.
@pytest.mark.parametrize(
    REPORT,
    [
        lambda: hit(path=TOO_LONG),
        lambda: hit(query=TOO_LONG),
        lambda: hit(body=TOO_BIG_BODY),
        lambda: hit(method=""),
        lambda: hit(status_code=99),
        lambda: hit(status_code=600),
        lambda: hit(headers=TOO_MANY_HEADERS),
        lambda: login(path=TOO_LONG),
        lambda: login(username=TOO_LONG_CREDENTIAL),
        lambda: login(password=TOO_LONG_CREDENTIAL),
        lambda: install(path=TOO_LONG),
        lambda: install(site_title=TOO_LONG_CREDENTIAL),
        lambda: install(username=TOO_LONG_CREDENTIAL),
        lambda: install(email=TOO_LONG_CREDENTIAL),
        lambda: install(password=TOO_LONG_CREDENTIAL),
        lambda: xmlrpc_logins(attempts=0),
        # More calls than a 1 MiB body can hold.
        lambda: xmlrpc_logins(attempts=8193),
    ],
)
def test_ingest_rejects_out_of_bounds_reports(report: Callable[[], BaseModel]):
    with pytest.raises(ValidationError):
        _ = report()


def test_the_tarpit_lets_the_first_attempts_through_then_slows_down_to_a_cap():
    assert tarpit_delay_ms(0) == 0
    assert tarpit_delay_ms(TARPIT_FREE_ATTEMPTS - 1) == 0
    assert tarpit_delay_ms(TARPIT_FREE_ATTEMPTS) == TARPIT_STEP_MS
    assert tarpit_delay_ms(TARPIT_FREE_ATTEMPTS + 1) == 2 * TARPIT_STEP_MS
    assert tarpit_delay_ms(1_000_000) == TARPIT_MAX_DELAY_MS


def test_an_installed_account_keeps_its_chosen_password_trimmed_as_wordpress_stores_it():
    assert account_password(" hunter2\t\n") == ("hunter2", False)


@pytest.mark.parametrize(CHOSEN, ["", " \t\r\n\0\x0b"])
def test_an_install_without_a_password_gets_a_made_up_one_like_wordpress_gives(
    chosen: str,
):
    password, generated = account_password(chosen)
    assert generated
    assert len(password) == 12
    assert password.isascii()
    assert password.isalnum()
    assert account_password(chosen)[0] != password


@pytest.mark.anyio
async def test_only_an_installed_account_with_its_own_password_opens(
    db_conn: AsyncConnection,
):
    username, email, password = "test-installed-admin", "test@example.net", "chosen"

    async def outcome(login: str, tried: str) -> tuple[bool, bool]:
        recorded = await record_login(
            db_conn,
            TEST_IP,
            LOGIN_PATH,
            Credentials(username=login, password=tried),
            checked=True,
        )
        return recorded.was_fake_success, recorded.known_account

    async with db_conn.transaction(force_rollback=True):
        assert await outcome(username, password) == (False, False)
        _ = await queries.create_install_attempt(
            db_conn,
            ip_address=TEST_IP,
            path=INSTALL_PATH,
            site_title="",
            username=username,
            email=email,
            password=password,
            password_generated=False,
        )
        assert await outcome(username, password) == (True, True)
        assert await outcome(email, password) == (True, True)
        assert await outcome(username, "wrong") == (False, True)
        assert await outcome("test-someone-else", password) == (False, False)


@pytest.mark.anyio
async def test_an_install_from_a_private_address_opens_nothing(
    db_conn: AsyncConnection,
):
    username, password = "test-own-install", "test"
    async with db_conn.transaction(force_rollback=True):
        _ = await queries.create_install_attempt(
            db_conn,
            ip_address=PRIVATE_IP,
            path=INSTALL_PATH,
            site_title="",
            username=username,
            email="test@example.net",
            password=password,
            password_generated=False,
        )
        attempt = Credentials(username=username, password=password)
        recorded = await record_login(
            db_conn, TEST_IP, LOGIN_PATH, attempt, checked=True
        )
        assert (recorded.was_fake_success, recorded.known_account) == (False, False)


def test_each_author_always_has_the_same_weak_password_and_nobody_else_has_one():
    passwords = {author: author_password(author) for author in AUTHORS}
    assert None not in passwords.values()
    assert passwords == {author: author_password(author) for author in AUTHORS}
    assert author_password(AUTHOR.upper()) == passwords[AUTHOR]
    assert author_password("admin") is None


@pytest.mark.anyio
async def test_an_author_opens_with_their_weak_password_only_when_wordpress_checks_it(
    db_conn: AsyncConnection,
):
    password = author_password(AUTHOR)
    assert password is not None

    async def opens(username: str, tried: str, *, checked: bool = True) -> bool:
        attempt = Credentials(username=username, password=tried)
        recorded = await record_login(
            db_conn, TEST_IP, LOGIN_PATH, attempt, checked=checked
        )
        return recorded.was_fake_success

    async with db_conn.transaction(force_rollback=True):
        assert await opens(AUTHOR, password)
        assert await opens(AUTHOR.upper(), password)
        assert not await opens(AUTHOR, password + FILLER)
        assert not await opens("admin", password)
        assert not await opens(AUTHOR, password, checked=False)


@pytest.mark.anyio
async def test_an_xmlrpc_request_records_every_login_but_checks_none_after_one_fails(
    db_conn: AsyncConnection,
):
    password = author_password(AUTHOR)
    assert password is not None
    right = Credentials(username=AUTHOR, password=password)
    wrong = Credentials(username=AUTHOR, password=password + FILLER)
    origin = IPv4Address(TEST_IP)

    async with db_conn.transaction(force_rollback=True):
        before = await queries.count_login_attempts_since(
            db_conn, ip_address=TEST_IP, since=datetime.min.replace(tzinfo=UTC)
        )
        outcome = await report_xmlrpc_logins(
            XmlrpcLogins(path=XMLRPC_PATH, attempts=[right, wrong, right]),
            db_conn,
            origin,
        )
        assert outcome.successes == [True, False, False]
        after = await queries.count_login_attempts_since(
            db_conn, ip_address=TEST_IP, since=datetime.min.replace(tzinfo=UTC)
        )
        assert (after or 0) - (before or 0) == 3


@pytest.mark.anyio
async def test_an_xmlrpc_request_records_only_so_many_logins(db_conn: AsyncConnection):
    sent = MAX_RECORDED_XMLRPC_LOGINS + 5
    since = datetime.min.replace(tzinfo=UTC)
    async with db_conn.transaction(force_rollback=True):
        before = await queries.count_login_attempts_since(
            db_conn, ip_address=TEST_IP, since=since
        )
        outcome = await report_xmlrpc_logins(
            xmlrpc_logins(attempts=sent), db_conn, IPv4Address(TEST_IP)
        )
        after = await queries.count_login_attempts_since(
            db_conn, ip_address=TEST_IP, since=since
        )
    assert outcome.successes == [False] * sent
    assert (after or 0) - (before or 0) == MAX_RECORDED_XMLRPC_LOGINS


def test_submitted_text_is_cut_and_its_nuls_are_visible():
    attempt = login(path=FILLER * 9000, username="admin\0", password=FILLER * 9000)
    assert attempt.username == "admin\\x00"
    assert len(attempt.password) == len(attempt.path) == MAX_STORED_TEXT
    assert len(install(username=FILLER * 9000).username) == MAX_STORED_TEXT
