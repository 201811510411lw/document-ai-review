import os
from pathlib import Path

import pytest

from app.core.config import (
    CONFIG_FILE_ENV_KEY,
    PROJECT_ENV_KEYS,
    Settings,
    load_local_env,
    load_yaml_config_values,
)


def test_load_local_env_reads_yaml_config_and_dotenv_secrets(tmp_path, monkeypatch):
    project_root = tmp_path
    config_dir = project_root / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        """
runtime:
  debug: true
openai:
  base_url: https://config.example/v1
  max_attempts: 2
business_license:
  qwen_ocr:
    model: qwen-config
    max_pages: 7
    stop_after_first_license: true
tobacco_license:
  qwen_ocr:
    model: tobacco-qwen-config
aliyun_ocr:
  body_options:
    prob: true
    table: false
  rotation_order:
    - 270
    - 0
starrocks:
  host: starrocks.example.test
  port: 9030
  database: work_temp
oa_source_mysql:
  host: oa-mysql.example.test
  port: 3306
  database: ecology
oa_source_files:
  nas_root: /data
  path_mappings:
    /usr/weaver/datas: /data/oaec
oa_auto_review:
  tobacco_license_qwen_ocr_model: qwen-oa-config
  callback_url: http://oa.example.test/api/bicallback/result
wecom:
  reviewer_user_ids:
    - zhangsan
    - lisi
""",
        encoding="utf-8",
    )
    (project_root / ".env").write_text(
        "OPENAI_API_KEY=secret-key\n"
        "STARROCKS_USER=starrocks-user\n"
        "STARROCKS_PASSWORD=starrocks-password\n"
        "OA_AUTO_REVIEW_CALLBACK_TOKEN=callback-secret-from-dotenv\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)

    load_local_env(project_root)

    assert os.environ["OPENAI_BASE_URL"] == "https://config.example/v1"
    assert os.environ["BUSINESS_LICENSE_QWEN_OCR_MODEL"] == "qwen-config"
    assert os.environ["TOBACCO_LICENSE_QWEN_OCR_MODEL"] == "tobacco-qwen-config"
    assert os.environ["BUSINESS_LICENSE_QWEN_OCR_MAX_PAGES"] == "7"
    assert os.environ["BUSINESS_LICENSE_QWEN_OCR_STOP_AFTER_FIRST_LICENSE"] == "true"
    assert os.environ["ALIYUN_OCR_BODY_JSON"] == '{"prob":true,"table":false}'
    assert os.environ["ALIYUN_OCR_ROTATION_ORDER"] == "270,0"
    assert os.environ["WECOM_REVIEWER_USER_IDS"] == "zhangsan,lisi"
    assert os.environ["STARROCKS_HOST"] == "starrocks.example.test"
    assert os.environ["STARROCKS_PORT"] == "9030"
    assert os.environ["STARROCKS_DATABASE"] == "work_temp"
    assert os.environ["OA_SOURCE_MYSQL_HOST"] == "oa-mysql.example.test"
    assert os.environ["OA_SOURCE_MYSQL_PORT"] == "3306"
    assert os.environ["OA_SOURCE_MYSQL_DATABASE"] == "ecology"
    assert os.environ["OA_NAS_ROOT"] == "/data"
    assert os.environ["OA_NAS_PATH_MAPPINGS"] == (
        '{"/usr/weaver/datas":"/data/oaec"}'
    )
    assert os.environ["OA_AUTO_REVIEW_CALLBACK_URL"] == (
        "http://oa.example.test/api/bicallback/result"
    )
    assert os.environ["OA_AUTO_REVIEW_CALLBACK_TOKEN"] == "callback-secret-from-dotenv"
    assert os.environ["OA_AUTO_REVIEW_TOBACCO_LICENSE_QWEN_OCR_MODEL"] == (
        "qwen-oa-config"
    )
    assert os.environ["STARROCKS_USER"] == "starrocks-user"
    assert os.environ["STARROCKS_PASSWORD"] == "starrocks-password"
    assert os.environ["OPENAI_API_KEY"] == "secret-key"


def test_load_local_env_keeps_explicit_shell_env(tmp_path, monkeypatch):
    project_root = tmp_path
    config_dir = project_root / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        """
openai:
  base_url: https://config.example/v1
business_license:
  qwen_ocr:
    model: qwen-config
""",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://stale.example/v1")

    load_local_env(project_root)

    assert os.environ["OPENAI_BASE_URL"] == "https://stale.example/v1"
    assert os.environ["BUSINESS_LICENSE_QWEN_OCR_MODEL"] == "qwen-config"


def test_load_local_env_ignores_non_secret_values_in_dotenv(tmp_path, monkeypatch):
    project_root = tmp_path
    config_dir = project_root / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        """
openai:
  base_url: https://config.example/v1
""",
        encoding="utf-8",
    )
    (project_root / ".env").write_text(
        "OPENAI_BASE_URL=https://dotenv.example/v1\nOPENAI_API_KEY=secret-key\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)

    load_local_env(project_root)

    assert os.environ["OPENAI_BASE_URL"] == "https://config.example/v1"
    assert os.environ["OPENAI_API_KEY"] == "secret-key"


def test_load_local_env_supports_config_file_env(tmp_path, monkeypatch):
    project_root = tmp_path
    config_dir = project_root / "config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        """
openai:
  base_url: https://local.example/v1
""",
        encoding="utf-8",
    )
    mounted_config = tmp_path / "mounted-app.yaml"
    mounted_config.write_text(
        """
openai:
  base_url: https://mounted.example/v1
""",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)
    monkeypatch.setenv(CONFIG_FILE_ENV_KEY, str(mounted_config))

    load_local_env(project_root)

    assert os.environ["OPENAI_BASE_URL"] == "https://mounted.example/v1"


def test_load_yaml_config_values_rejects_non_mapping(tmp_path):
    config_path = tmp_path / "app.yaml"
    config_path.write_text("- invalid\n", encoding="utf-8")

    with pytest.raises(RuntimeError):
        load_yaml_config_values(config_path)


def test_oa_legacy_dotenv_values_reach_settings(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "OA_BASE_URL=https://legacy.example.test\n"
        "OA_APPID=legacy-app\n"
        "OA_SPK=legacy-public-key\n"
        "OA_SECRET=legacy-secret\n"
        "OPENAI_BASE_URL=https://ignored.example.test\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_base_url == "https://legacy.example.test"
    assert configured.oa_workflow_app_id == "legacy-app"
    assert configured.oa_workflow_server_public_key == "legacy-public-key"
    assert configured.oa_workflow_server_secret == "legacy-secret"
    assert "OPENAI_BASE_URL" not in os.environ


def test_oa_canonical_values_win_with_mixed_sources_and_blank_fallback(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        "oa_workflow:\n  base_url: https://yaml.example.test\n  app_id: yaml-app\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "OA_BASE_URL=https://legacy.example.test\n"
        "OA_APPID=legacy-app\n"
        "OA_SPK=legacy-public-key\n"
        "OA_SECRET=legacy-secret\n"
        "OA_WORKFLOW_SERVER_PUBLIC_KEY=canonical-public-key\n"
        "OA_WORKFLOW_SERVER_SECRET=   \n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_base_url == "https://yaml.example.test"
    assert configured.oa_workflow_app_id == "yaml-app"
    assert configured.oa_workflow_server_public_key == "canonical-public-key"
    assert configured.oa_workflow_server_secret == "legacy-secret"


def test_oa_nonblank_canonical_shell_values_win_for_all_fields(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "OA_BASE_URL=https://legacy.example.test\n"
        "OA_APPID=legacy-app\n"
        "OA_SPK=legacy-public-key\n"
        "OA_SECRET=legacy-secret\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)
    monkeypatch.setenv("OA_WORKFLOW_BASE_URL", "https://canonical.example.test")
    monkeypatch.setenv("OA_WORKFLOW_APP_ID", "canonical-app")
    monkeypatch.setenv("OA_WORKFLOW_SERVER_PUBLIC_KEY", "canonical-public-key")
    monkeypatch.setenv("OA_WORKFLOW_SERVER_SECRET", "canonical-secret")

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_base_url == "https://canonical.example.test"
    assert configured.oa_workflow_app_id == "canonical-app"
    assert configured.oa_workflow_server_public_key == "canonical-public-key"
    assert configured.oa_workflow_server_secret == "canonical-secret"


def test_oa_blank_yaml_values_fall_back_to_legacy_dotenv(tmp_path, monkeypatch):
    config_dir = tmp_path / "app-config"
    config_dir.mkdir()
    (config_dir / "app.yaml").write_text(
        "oa_workflow:\n  base_url: '  '\n  app_id: ''\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "OA_BASE_URL=https://legacy.example.test\nOA_APPID=legacy-app\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_base_url == "https://legacy.example.test"
    assert configured.oa_workflow_app_id == "legacy-app"


def test_oa_shell_values_override_dotenv_and_blank_canonical_values_fall_back(
    tmp_path, monkeypatch
):
    (tmp_path / ".env").write_text(
        "OA_BASE_URL=https://dotenv.example.test\n"
        "OA_APPID=dotenv-app\n"
        "OA_SPK=dotenv-public-key\n"
        "OA_SECRET=dotenv-secret\n",
        encoding="utf-8",
    )
    _clear_project_env(monkeypatch)
    monkeypatch.setenv("OA_BASE_URL", "https://shell.example.test")
    monkeypatch.setenv("OA_APPID", "shell-app")
    monkeypatch.setenv("OA_SPK", "shell-public-key")
    monkeypatch.setenv("OA_SECRET", "shell-secret")
    monkeypatch.setenv("OA_WORKFLOW_BASE_URL", "   ")
    monkeypatch.setenv("OA_WORKFLOW_APP_ID", "")
    monkeypatch.setenv("OA_WORKFLOW_SERVER_PUBLIC_KEY", "")
    monkeypatch.setenv("OA_WORKFLOW_SERVER_SECRET", "  ")

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_base_url == "https://shell.example.test"
    assert configured.oa_workflow_app_id == "shell-app"
    assert configured.oa_workflow_server_public_key == "shell-public-key"
    assert configured.oa_workflow_server_secret == "shell-secret"


def test_oa_token_does_not_replace_missing_server_secret(tmp_path, monkeypatch):
    _clear_project_env(monkeypatch)
    monkeypatch.setenv("OA_TOKEN", "temporary-token")
    monkeypatch.setenv("OA_BASE_URL", "https://legacy.example.test")
    monkeypatch.setenv("OA_APPID", "legacy-app")
    monkeypatch.setenv("OA_SPK", "legacy-public-key")

    load_local_env(tmp_path)
    configured = Settings()

    assert configured.oa_workflow_server_secret == ""


def _clear_project_env(monkeypatch):
    for key in PROJECT_ENV_KEYS | {CONFIG_FILE_ENV_KEY}:
        monkeypatch.delenv(key, raising=False)
