import pytest

from app.core.config import (
    CONFIG_FILE_ENV_KEY,
    Settings,
    load_local_env,
    load_yaml_config_values,
)


ACCOUNT_NAMES_ENV = "RPA_VERIFICATION_YINDAO_ACCOUNT_NAMES"


def test_yaml_account_names_load_in_order_without_blanks_or_duplicates(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        """
rpa_verification:
  tobacco_license:
    yindao:
      account_names:
        - " robot-a "
        - ""
        - robot-b
        - robot-a
""",
        encoding="utf-8",
    )
    monkeypatch.delenv(CONFIG_FILE_ENV_KEY, raising=False)
    monkeypatch.setenv(ACCOUNT_NAMES_ENV, "fixture")
    monkeypatch.delenv(ACCOUNT_NAMES_ENV)

    load_local_env(tmp_path)

    assert Settings().rpa_verification_yindao_account_names == ("robot-a", "robot-b")


@pytest.mark.parametrize("value", ["robot-a", "[robot-a, 42]"])
def test_yaml_account_names_require_a_list_of_strings(tmp_path, value):
    config_file = tmp_path / "app.yaml"
    config_file.write_text(
        "rpa_verification:\n"
        "  tobacco_license:\n"
        "    yindao:\n"
        f"      account_names: {value}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="account_names"):
        load_yaml_config_values(config_file)


@pytest.mark.parametrize(
    "value",
    ['[" robot-a ", "", "robot-b", "robot-a"]', " robot-a ,,robot-b,robot-a"],
)
def test_account_names_environment_supports_json_and_commas(monkeypatch, value):
    monkeypatch.setenv(ACCOUNT_NAMES_ENV, value)

    assert Settings().rpa_verification_yindao_account_names == ("robot-a", "robot-b")


@pytest.mark.parametrize("value", [None, "", "[]"])
def test_missing_or_empty_account_names_leave_legacy_account_available(monkeypatch, value):
    monkeypatch.delenv(ACCOUNT_NAMES_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(ACCOUNT_NAMES_ENV, value)

    config = Settings(rpa_verification_yindao_account_name="legacy")

    assert config.rpa_verification_yindao_account_names == ()
    assert config.rpa_verification_yindao_account_name == "legacy"


@pytest.mark.parametrize("value", ['["robot-a", 42]', '["robot-a"', '{"robot-a": true}'])
def test_invalid_account_list_environment_is_rejected(monkeypatch, value):
    monkeypatch.setenv(ACCOUNT_NAMES_ENV, value)

    with pytest.raises(ValueError, match=ACCOUNT_NAMES_ENV):
        Settings()
