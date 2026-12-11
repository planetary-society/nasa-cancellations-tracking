"""The mirror's fail-loud contract: only the CONNECT is "unavailable".

`psycopg.errors.QueryCanceled` - what a `statement_timeout` raises - subclasses
`OperationalError`, so catching the query phase alongside the connect would
report a timed-out 10-minute query as an absent mirror and exit the run 0. These
tests run against a fake psycopg installed into `sys.modules`, which is reachable
because `mirror._cursor` imports the driver at call time rather than on import.
"""

import sys
from contextlib import nullcontext
from types import ModuleType

import pytest

from nasatrack import mirror
from tests.test_merge import row
from tests.test_shared_conditions import row as mirror_row


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self.conn.raises is not None:
            raise self.conn.raises


class FakeConnection:
    def __init__(self, raises=None):
        self.raises = raises
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def cursor(self, row_factory=None):
        return FakeCursor(self)


def install_fake_psycopg(monkeypatch, connect):
    """A psycopg whose exception hierarchy matches the real one."""
    monkeypatch.setattr(mirror, "load_dotenv", lambda: None)
    for name in ("DATABASE_URI", "DB_USER", "DB_PASS", "DB_HOST", "DB_URI", "DB_PORT", "DB_NAME"):
        monkeypatch.delenv(name, raising=False)
    psycopg = ModuleType("psycopg")

    class OperationalError(Exception):
        pass

    class QueryCanceled(OperationalError):
        """SQLSTATE 57014, exactly as psycopg models it: an OperationalError."""

    psycopg.OperationalError = OperationalError
    psycopg.connect = connect
    rows = ModuleType("psycopg.rows")
    rows.dict_row = dict
    psycopg.rows = rows
    monkeypatch.setitem(sys.modules, "psycopg", psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)
    # Credentials, so `_cursor` gets as far as connecting.
    monkeypatch.setenv("POSTGRES_USER", "reader")
    monkeypatch.setenv("POSTGRES_PASSWORD", "pass@word/123")
    monkeypatch.setenv("POSTGRES_DB", "data_store_api")
    monkeypatch.setenv("POSTGRES_HOST", "mirror.local")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    return QueryCanceled


def test_an_unreachable_host_is_reported_as_unavailable(monkeypatch):
    def connect(*args, **kwargs):
        raise sys.modules["psycopg"].OperationalError("could not connect to server")

    install_fake_psycopg(monkeypatch, connect)
    with pytest.raises(mirror.LocalMirrorUnavailableError), mirror._cursor(120):
        pass


def test_a_statement_timeout_is_not_reported_as_unavailable(monkeypatch):
    # The whole point: a query that blew its timeout must fail the run, not
    # quietly skip the door and let CI publish yesterday's part as today's.
    conn = FakeConnection()
    query_canceled = install_fake_psycopg(monkeypatch, lambda *a, **k: conn)
    conn.raises = query_canceled("canceling statement due to statement timeout")

    with pytest.raises(query_canceled), mirror._cursor(120):
        pass
    assert conn.closed


def test_a_healthy_connection_yields_a_cursor(monkeypatch):
    conn = FakeConnection()

    def connect(**kwargs):
        assert kwargs == {
            "user": "reader",
            "password": "pass@word/123",
            "dbname": "data_store_api",
            "host": "mirror.local",
            "port": "5433",
            "connect_timeout": mirror.CONNECT_TIMEOUT_S,
        }
        return conn

    install_fake_psycopg(monkeypatch, connect)
    with mirror._cursor(600) as cur:
        assert cur.conn is conn
    assert conn.closed


def test_incomplete_postgres_settings_skip_connection(monkeypatch):
    install_fake_psycopg(monkeypatch, lambda **kwargs: pytest.fail("unexpected connection"))
    monkeypatch.setenv("POSTGRES_HOST", "")
    assert not mirror.is_configured()
    with (
        pytest.raises(mirror.LocalMirrorUnavailableError, match="POSTGRES_HOST"),
        mirror._cursor(120),
    ):
        pass


@pytest.mark.parametrize("host_var", ["DB_HOST", "DB_URI"])
def test_legacy_settings_still_connect(monkeypatch, host_var):
    settings = {}

    def connect(**kwargs):
        settings.update(kwargs)
        return FakeConnection()

    install_fake_psycopg(monkeypatch, connect)
    for name in mirror.POSTGRES_ENV.values():
        monkeypatch.delenv(name)
    for key, value in {
        "DB_USER": "reader",
        "DB_PASS": "a/b@c",
        "DB_NAME": "mirror",
        host_var: "old.local",
        "DB_PORT": "5432",
    }.items():
        monkeypatch.setenv(key, value)
    assert mirror.is_configured()
    with mirror._cursor(10):
        pass
    assert settings["host"] == "old.local" and settings["password"] == "a/b@c"


def test_legacy_dsn_is_passed_intact(monkeypatch):
    install_fake_psycopg(monkeypatch, lambda **kwargs: FakeConnection())
    monkeypatch.delenv("POSTGRES_PASSWORD")
    dsn = "postgresql://old.local/mirror?sslmode=require"
    monkeypatch.setenv("DATABASE_URI", dsn)
    assert mirror._connection_settings() == {"conninfo": dsn}


def test_mirror_fetches_clearing_evidence_for_exact_and_unambiguous_tracked_awards(monkeypatch):
    tracked = [
        row("CONT_AWD_ID", source="api", award_id="SHARED-PIID"),
        row("PIID:ONLY-IDV", source="api", award_id="ONLY-IDV", award_type="idv"),
    ]

    class Cursor:
        def execute(self, sql, params):
            assert params["tracked_ids"] == ["CONT_AWD_ID"]
            assert params["native_ids"] == ["ONLY-IDV"]
            assert params["native_types"] == ["idv"]
            assert "generated_unique_award_id = ANY(%(tracked_ids)s)" in sql
            assert "HAVING count(DISTINCT n.award_id) = 1" in sql

        def fetchall(self):
            return [
                mirror_row("ADMINISTRATIVE MODIFICATION", action_type="X")
                | {"generated_unique_award_id": "CONT_AWD_ID", "native_award_id": "SHARED-PIID"}
            ]

    monkeypatch.setattr(mirror, "_cursor", lambda timeout: nullcontext(Cursor()))
    accepted, excluded = mirror.fetch_termination_verdicts(tracked_awards=tracked)
    assert not accepted
    assert [txn.generated_award_id for txn in excluded] == ["CONT_AWD_ID"]
