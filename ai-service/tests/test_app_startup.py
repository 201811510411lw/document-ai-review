from app import main
from app.core.config import settings


class StubScheduler:
    def __init__(self, *args, **kwargs):
        self.started = False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False


def test_oa_recovery_scheduler_starts_without_callback_authentication(monkeypatch):
    monkeypatch.setattr(
        settings,
        "oa_auto_review_callback_url",
        "https://oa.example.test/api/bicallback/result",
    )
    monkeypatch.setattr(settings, "oa_auto_review_callback_token", "")
    monkeypatch.setattr(main, "mysql_settings_from_env", lambda prefix: object())
    monkeypatch.setattr(main, "DailyReviewScheduler", StubScheduler)
    monkeypatch.setattr(main, "build_review_result_repository_from_env", object)
    monkeypatch.setattr(main, "HttpOaAutoReviewCallbackClient", lambda *args, **kwargs: object())
    monkeypatch.setattr(main, "MySqlFetchClient", lambda *args, **kwargs: object())
    monkeypatch.setattr(main, "TobaccoLicenseFileStore", object)
    monkeypatch.setattr(main, "OaReviewRecoveryScheduler", StubScheduler)
    monkeypatch.setattr(main, "_scheduler", None)
    monkeypatch.setattr(main, "_oa_recovery_scheduler", None)

    main.start_scheduler()

    assert isinstance(main._oa_recovery_scheduler, StubScheduler)
    assert main._oa_recovery_scheduler.started is True
