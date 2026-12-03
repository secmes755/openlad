"""VLM OCR fallback must use the unified, hot-reloadable model client.

Contract under test: OCREngine._recognize_vlm() no longer posts directly to
settings.CHART_VLM_BASE_URL. It calls ModelClient.generate_with_image(), so the
endpoint, model and Authorization header come from the same runtime config the
admin panel hot-reloads. A direct request used to keep hitting the old endpoint
after a config save and could be sent without any auth header at all.

Pinned behavior: with a mocked endpoint the fallback returns the extracted text
with engine="vlm" metadata; the request carries the configured base URL, model
and bearer token; a save that swaps those attributes is honoured on the next
call; and endpoint failures still surface as metadata errors.
"""
from unittest.mock import Mock

import pytest

from core.config import settings
from core.models.client import ModelClient


def _real_pil_image():
    """Return real PIL.Image or skip (CI stub-injection guard, same as
    tests/test_ocr_endpoint.py)."""
    try:
        from PIL import Image
    except ImportError:
        pytest.skip("Pillow not installed")
    if not hasattr(Image, "new"):
        pytest.skip("PIL.Image stubbed (Pillow absent in this env)")
    return Image


def _make_model_client(monkeypatch, *, llm_url="http://cfg-llm/v1",
                       llm_key="cfg-llm-key", llm_model="cfg-vlm",
                       ocr_url="", ocr_key="cfg-ocr-key", ocr_model="cfg-ocr"):
    """Build a real ModelClient over a stubbed settings registry and a mocked
    HTTP session, then install it as the shared singleton for the OCR call."""
    from core.models import client as client_mod

    cfg = {
        "llm_url": llm_url, "llm_api_key": llm_key, "llm_model": llm_model,
        "emb_url": "http://cfg-emb/v1", "emb_api_key": "cfg-emb-key",
        "emb_model": "cfg-emb",
        "ocr_url": ocr_url, "ocr_api_key": ocr_key, "ocr_model": ocr_model,
    }
    monkeypatch.setattr(
        "core.services.model_config.get_model_settings", lambda: dict(cfg))
    client = client_mod.ModelClient()

    response = Mock(status_code=200)
    response.json.return_value = {
        "choices": [{"message": {"content": "extracted page text"},
                     "finish_reason": "stop"}]
    }
    session = Mock()
    session.post.return_value = response
    client._session = session
    monkeypatch.setattr("core.models.get_model_client", lambda: client)
    return client, session, response


def test_vlm_fallback_returns_extracted_text(monkeypatch, tmp_path):
    Image = _real_pil_image()
    from core.ingestion.preprocessing.ocr_engine import OCREngine

    img_file = tmp_path / "page1.png"
    Image.new("RGB", (16, 16), "white").save(img_file, "PNG")
    _, session, _ = _make_model_client(monkeypatch)

    text, results, meta = OCREngine()._recognize_vlm(str(img_file), 1)

    assert session.post.called, "VLM endpoint was never called"
    assert text == "extracted page text"
    assert meta.get("engine") == "vlm"
    assert "error" not in meta
    assert len(results) == 1 and results[0].text == "extracted page text"


def test_vlm_fallback_carries_configured_url_model_and_auth(monkeypatch, tmp_path):
    """The endpoint/model/key must come from runtime configuration, not a
    hardcoded URL or an unauthenticated request."""
    Image = _real_pil_image()
    from core.ingestion.preprocessing.ocr_engine import OCREngine

    img_file = tmp_path / "page1.png"
    Image.new("RGB", (16, 16), "white").save(img_file, "PNG")
    _, session, _ = _make_model_client(
        monkeypatch, llm_url="http://configured-llm/v1",
        llm_key="configured-key", llm_model="configured-vlm")

    OCREngine()._recognize_vlm(str(img_file), 1)

    args, kwargs = session.post.call_args
    assert args[0] == "http://configured-llm/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer configured-key"
    assert kwargs["json"]["model"] == "configured-vlm"
    assert kwargs["timeout"] == settings.LLM_REQUEST_TIMEOUT
    image_part = kwargs["json"]["messages"][0]["content"][1]
    assert image_part["type"] == "image_url"
    assert image_part["image_url"]["url"].startswith("data:image/png;base64,")


def test_vlm_fallback_prefers_configured_ocr_endpoint(monkeypatch, tmp_path):
    """endpoint="auto": the dedicated OCR endpoint wins when it is configured."""
    Image = _real_pil_image()
    from core.ingestion.preprocessing.ocr_engine import OCREngine

    img_file = tmp_path / "page1.png"
    Image.new("RGB", (16, 16), "white").save(img_file, "PNG")
    _, session, _ = _make_model_client(
        monkeypatch, ocr_url="http://configured-ocr/v1",
        ocr_key="ocr-secret", ocr_model="ocr-vlm")

    text, _, meta = OCREngine()._recognize_vlm(str(img_file), 1)

    args, kwargs = session.post.call_args
    assert text == "extracted page text" and "error" not in meta
    assert args[0] == "http://configured-ocr/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer ocr-secret"
    assert kwargs["json"]["model"] == "ocr-vlm"


def test_vlm_fallback_follows_hot_reloaded_settings(monkeypatch, tmp_path):
    """A config save swaps endpoint/key/model on the live client; the next OCR
    fallback must use the new backend instead of the one captured at import."""
    Image = _real_pil_image()
    from core.ingestion.preprocessing.ocr_engine import OCREngine

    img_file = tmp_path / "page1.png"
    Image.new("RGB", (16, 16), "white").save(img_file, "PNG")
    client, session, _ = _make_model_client(monkeypatch)
    engine = OCREngine()

    engine._recognize_vlm(str(img_file), 1)
    assert session.post.call_args.args[0] == "http://cfg-llm/v1/chat/completions"

    # What reload_model_client() does on an admin save.
    client.llm_base_url = "http://hot-reloaded/v1"
    client.llm_api_key = "hot-key"
    client.llm_model = "hot-vlm"

    engine._recognize_vlm(str(img_file), 1)
    args, kwargs = session.post.call_args
    assert args[0] == "http://hot-reloaded/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer hot-key"
    assert kwargs["json"]["model"] == "hot-vlm"


def test_vlm_fallback_surfaces_endpoint_errors(monkeypatch, tmp_path):
    """A failing endpoint must surface an error, not silently pass."""
    Image = _real_pil_image()
    from core.ingestion.preprocessing.ocr_engine import OCREngine

    img_file = tmp_path / "page1.png"
    Image.new("RGB", (16, 16), "white").save(img_file, "PNG")
    _, _, response = _make_model_client(monkeypatch)
    # 400 is a deterministic rejection: ModelClient fails fast, no retry sleep.
    response.status_code = 400
    response.text = "bad request"

    text, results, meta = OCREngine()._recognize_vlm(str(img_file), 1)

    assert text == "" and results == []
    assert "error" in meta
