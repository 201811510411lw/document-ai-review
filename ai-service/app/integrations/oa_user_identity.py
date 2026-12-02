from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.integrations.mysql_client import MySqlFetchClient, mysql_settings_from_env


class OaUserIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    oa_user_id: StrictInt = Field(gt=0)
    oa_login_id: str
    name: str | None = None


class OaUserIdentityError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


_LOOKUP_SQL = """
SELECT ID, LOGINID, LASTNAME
FROM hrmresource
WHERE BINARY LOGINID = BINARY %s
LIMIT 2
"""


class OaUserIdentityResolver:
    def __init__(self, client_factory: Callable[[], MySqlFetchClient]) -> None:
        self._client_factory = client_factory

    def resolve(self, wecom_user_id: str) -> OaUserIdentity:
        if not isinstance(wecom_user_id, str) or not wecom_user_id.strip():
            raise OaUserIdentityError("missing", "WeCom user ID is required")

        client = None
        try:
            try:
                client = self._client_factory()
                rows = client.fetch_all(_LOOKUP_SQL, (wecom_user_id,))
            finally:
                if client is not None:
                    client.close()

            # A case-insensitive collation or an unexpected adapter must not change identity semantics.
            if any(row.get("LOGINID") != wecom_user_id for row in rows):
                raise OaUserIdentityError("unavailable", "OA user identity lookup is unavailable")
            if not rows:
                raise OaUserIdentityError("missing", "OA user identity was not found")
            if len(rows) > 1:
                raise OaUserIdentityError("ambiguous", "OA user identity is ambiguous")

            row = rows[0]
            return OaUserIdentity(
                oa_user_id=row["ID"],
                oa_login_id=row["LOGINID"],
                name=row.get("LASTNAME"),
            )
        except OaUserIdentityError:
            raise
        except Exception as exc:
            raise OaUserIdentityError(
                "unavailable", "OA user identity lookup is unavailable"
            ) from exc


def create_oa_user_identity_resolver() -> OaUserIdentityResolver:
    return OaUserIdentityResolver(
        lambda: MySqlFetchClient(mysql_settings_from_env("OA_SOURCE_MYSQL"))
    )
