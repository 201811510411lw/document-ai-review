from io import BytesIO

import pytest
from PIL import Image

from app.tools.tobacco_license_ocr_adapter import QwenOcrTobaccoLicenseAdapter
from app.tools.vision_adapter import VisionInput


def _png_image_bytes() -> bytes:
    image = Image.new("RGB", (80, 120), "white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _install_stub_openai(monkeypatch, responses):
    calls = []

    class StubMessage:
        def __init__(self, content):
            self.content = content

    class StubChoice:
        def __init__(self, content):
            self.message = StubMessage(content)

    class StubResponse:
        def __init__(self, content):
            self.choices = [StubChoice(content)]

    class StubCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return StubResponse(responses[min(len(calls) - 1, len(responses) - 1)])

    class StubChat:
        completions = StubCompletions()

    class StubOpenAI:
        def __init__(self, **kwargs):
            self.chat = StubChat()

    import app.tools.tobacco_license_ocr_adapter as tobacco_adapter

    monkeypatch.setattr(tobacco_adapter, "OpenAI", StubOpenAI, raising=False)
    return calls


def test_tobacco_adapter_retries_sideways_image_and_uses_best_rotation(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("TOBACCO_LICENSE_QWEN_OCR_TRY_ROTATIONS", "true")
    responses = [
        (
            '{"document_type":"tobacco_license",'
            '"subject_name":"成都示例商贸有限公司"}'
        ),
        (
            '{"document_type":"tobacco_license",'
            '"subject_name":"成都示例商贸有限公司",'
            '"business_address":"成都市高新区天府大道 1 号",'
            '"legal_person":"张三",'
            '"license_no":"510100000001"}'
        ),
    ]
    calls = _install_stub_openai(monkeypatch, responses)

    result = QwenOcrTobaccoLicenseAdapter(model="qwen3.5-ocr").extract_text(
        VisionInput(content=_png_image_bytes(), mime_type="image/png")
    )

    assert len(calls) == 2
    assert result["structured_fields"]["business_address"] == "成都市高新区天府大道 1 号"
    assert result["structured_fields"]["license_no"] == "510100000001"
    assert result["metadata"]["rotations_attempted"] == [0, 90]
    assert result["metadata"]["selected_rotation"] == 90
    assert result["metadata"]["processed_pages"] == 1


def test_tobacco_adapter_skips_rotation_retry_when_disabled(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("TOBACCO_LICENSE_QWEN_OCR_TRY_ROTATIONS", "false")
    responses = [
        (
            '{"document_type":"tobacco_license",'
            '"subject_name":"成都示例商贸有限公司"}'
        ),
    ]
    calls = _install_stub_openai(monkeypatch, responses)

    result = QwenOcrTobaccoLicenseAdapter(model="qwen3.5-ocr").extract_text(
        VisionInput(content=_png_image_bytes(), mime_type="image/png")
    )

    assert len(calls) == 1
    assert result["structured_fields"]["subject_name"] == "成都示例商贸有限公司"
    assert result["metadata"]["rotations_attempted"] == [0]
    assert result["metadata"]["selected_rotation"] == 0


@pytest.mark.parametrize("primary_model", [None, "  "], ids=["default", "blank"])
def test_dual_readings_use_independent_qwen_requests_on_the_same_file(
    monkeypatch, tmp_path, default_tobacco_models, primary_model
):
    import json
    from types import SimpleNamespace

    from app.integrations.starrocks.tobacco_license_sources import TobaccoLicenseSourceFile
    from app.services.review_service import ReviewService
    from app.services.tobacco_consistency_extraction import extract_tobacco_candidates
    from app.services.tobacco_license_files import TobaccoLicenseStoredDocument, TobaccoLicenseStoredFile

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("TOBACCO_LICENSE_QWEN_OCR_TRY_ROTATIONS", "false")
    monkeypatch.setenv("TOBACCO_LICENSE_FILE_RECOGNITION_PROVIDER", "qwen_ocr")
    if primary_model is not None:
        default_tobacco_models.oa_auto_review_tobacco_license_qwen_ocr_model = primary_model
    calls = _install_stub_openai(monkeypatch, [
        json.dumps({
            "document_type": "tobacco_license",
            "license_no": number,
            "license_no_evidence": f"许可证号 {number}",
            "subject_name": subject,
        }, ensure_ascii=False)
        for number, subject in [("443037139280", "主模型商户"), ("440307139280", "另一商户")]
    ])
    path = tmp_path / "tobacco.png"
    path.write_bytes(_png_image_bytes())
    document = TobaccoLicenseStoredDocument(
        source=TobaccoLicenseSourceFile(
            store_code="L05020144", requestid=1001, docid=1002, imagefile_id=1003,
            document_role="tobacco_license", file_real_path="/data/oaec/tobacco.png",
        ),
        output_dir=str(tmp_path),
        files=[TobaccoLicenseStoredFile(
            file_name=path.name, relative_path=path.name, local_path=str(path),
            content_type="image/png", file_size=path.stat().st_size,
        )],
    )
    saved = []
    results, errors, audit = extract_tobacco_candidates(
        [document], review_service=ReviewService(repository=SimpleNamespace(save=saved.append)),
        store_identifier="L05020144",
    )
    assert not errors
    assert [call["model"] for call in calls] == ["qwen4-max", "qwen3.5-ocr"]
    assert calls[0]["messages"] == calls[1]["messages"]
    assert "443037139280" not in str(calls[1]["messages"])
    assert len({result.task_id for result in saved}) == 2
    assert results["tobacco_license"].task_id == saved[0].task_id
    assert audit.candidates() == ["443037139280", "440307139280"]
    assert audit.reviewer.license_no_evidence == "许可证号 440307139280"
    assert audit.main.metadata and audit.reviewer.metadata
