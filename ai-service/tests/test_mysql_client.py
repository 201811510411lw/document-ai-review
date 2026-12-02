from app.integrations.mysql_client import MySqlFetchClient, MySqlSettings


class StubCursor:
    def __init__(self):
        self.executed_sql = None
        self.executed_params = None

    def execute(self, sql, params=None):
        self.executed_sql = sql
        self.executed_params = params

    def fetchall(self):
        return [{"uuid": "cert-business-001"}]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class StubConnection:
    def __init__(self):
        self.cursor_obj = StubCursor()
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True

    def ping(self, reconnect=False):
        return None


def test_mysql_fetch_client_executes_sql_and_returns_dict_rows(monkeypatch):
    connection = StubConnection()
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        return connection

    monkeypatch.setattr("app.integrations.mysql_client.pymysql.connect", connect)
    client = MySqlFetchClient(
        MySqlSettings(
            host="127.0.0.1",
            port=3306,
            user="demo",
            password="secret",
            database="ods",
        )
    )

    rows = client.fetch_all("select 1")

    assert rows == [{"uuid": "cert-business-001"}]
    assert connection.cursor_obj.executed_sql == "select 1"
    assert connection.closed is False
    client.close()
    assert connection.closed is True
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["cursorclass"].__name__ == "DictCursor"


def test_mysql_fetch_client_keeps_source_table_mapping():
    tables = {"form": "formtable_main_283"}
    client = MySqlFetchClient(
        MySqlSettings(
            host="127.0.0.1",
            port=3306,
            user="demo",
            password="secret",
            database="ecology",
        ),
        source_tables=tables,
    )

    assert client.source_tables == tables


def test_mysql_fetch_client_binds_identity_lookup_parameter(monkeypatch):
    connection = StubConnection()
    monkeypatch.setattr("app.integrations.mysql_client.pymysql.connect", lambda **kwargs: connection)
    client = MySqlFetchClient(MySqlSettings(host="localhost", port=3306, user="demo", password="secret"))
    sql = "SELECT ID FROM hrmresource WHERE BINARY LOGINID = BINARY %s LIMIT 2"
    client.fetch_all(sql, ("LSYM006063",))
    assert connection.cursor_obj.executed_sql == sql
    assert connection.cursor_obj.executed_params == ("LSYM006063",)
    client.close()


def test_mysql_fetch_client_reuses_open_connection(monkeypatch):
    connections = [StubConnection(), StubConnection()]
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        return connections[len(calls) - 1]

    monkeypatch.setattr("app.integrations.mysql_client.pymysql.connect", connect)
    client = MySqlFetchClient(
        MySqlSettings(
            host="127.0.0.1",
            port=3306,
            user="demo",
            password="secret",
            database="ods",
        )
    )

    assert client.fetch_all("select 1") == [{"uuid": "cert-business-001"}]
    assert client.fetch_all("select 2") == [{"uuid": "cert-business-001"}]

    assert len(calls) == 1
    assert connections[0].cursor_obj.executed_sql == "select 2"
    assert connections[0].closed is False
