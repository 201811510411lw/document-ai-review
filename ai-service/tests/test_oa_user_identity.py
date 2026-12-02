import pytest

from app.integrations.oa_user_identity import (
    OaUserIdentityError,
    OaUserIdentityResolver,
    create_oa_user_identity_resolver,
)


class StubClient:
    def __init__(self, rows=None, error=None):
        self.rows = rows if rows is not None else []
        self.error = error
        self.calls = []
        self.closed = False

    def fetch_all(self, sql, params=None):
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        return self.rows

    def close(self):
        self.closed = True


def test_resolves_exact_login_id_with_bound_parameter():
    client = StubClient([{"ID": 6272, "LOGINID": "LSYM006063", "LASTNAME": "李某"}])

    identity = OaUserIdentityResolver(lambda: client).resolve("LSYM006063")

    assert identity.oa_user_id == 6272
    assert identity.oa_login_id == "LSYM006063"
    assert identity.name == "李某"
    sql, params = client.calls[0]
    assert "BINARY LOGINID = BINARY %s" in sql
    assert "LIMIT 2" in sql
    assert "LSYM006063" not in sql
    assert params == ("LSYM006063",)
    assert client.closed


@pytest.mark.parametrize("user_id", ["", "  ", None])
def test_rejects_empty_user_id_without_query(user_id):
    client = StubClient()

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve(user_id)

    assert error.value.code == "missing"
    assert client.calls == []


def test_missing_user_has_no_fallback():
    client = StubClient()

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve("unknown")

    assert error.value.code == "missing"
    assert client.closed


def test_duplicate_exact_login_id_is_ambiguous():
    client = StubClient([
        {"ID": 6272, "LOGINID": "LSYM006063"},
        {"ID": 6273, "LOGINID": "LSYM006063"},
    ])

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve("LSYM006063")

    assert error.value.code == "ambiguous"
    assert client.closed


def test_case_mismatch_is_rejected_even_if_database_returns_it():
    client = StubClient([{"ID": 6272, "LOGINID": "lsym006063"}])

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve("LSYM006063")

    assert error.value.code == "unavailable"
    assert client.closed


def test_user_id_is_bound_and_not_interpolated_into_sql():
    user_id = "LSYM006063' OR 1=1 --"
    client = StubClient()

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve(user_id)

    sql, params = client.calls[0]
    assert error.value.code == "missing"
    assert user_id not in sql
    assert params == (user_id,)
    assert client.closed


def test_sql_failure_is_sanitized_and_connection_is_closed():
    client = StubClient(error=RuntimeError("database secret"))

    with pytest.raises(OaUserIdentityError) as error:
        OaUserIdentityResolver(lambda: client).resolve("LSYM006063")

    assert error.value.code == "unavailable"
    assert "secret" not in str(error.value)
    assert client.closed


def test_factory_uses_oa_source_settings_at_lookup_time(monkeypatch):
    client = StubClient([{"ID": 6272, "LOGINID": "LSYM006063"}])
    settings_prefixes = []

    def settings_from_env(prefix):
        settings_prefixes.append(prefix)
        return object()

    monkeypatch.setattr("app.integrations.oa_user_identity.mysql_settings_from_env", settings_from_env)
    monkeypatch.setattr("app.integrations.oa_user_identity.MySqlFetchClient", lambda settings: client)
    resolver = create_oa_user_identity_resolver()

    assert settings_prefixes == []
    assert resolver.resolve("LSYM006063").oa_user_id == 6272
    assert settings_prefixes == ["OA_SOURCE_MYSQL"]
    assert client.closed
