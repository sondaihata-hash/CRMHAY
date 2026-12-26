import pytest

import creative_engine


def test_comfyui_url_rejects_non_local_hosts(monkeypatch):
    monkeypatch.setenv("CRM_CREATIVE_COMFYUI_URL", "https://api.example.com")
    status = creative_engine.get_status()
    assert status["connected"] is False
    assert "localhost" in status["message"]


def test_workflow_requires_api_format_and_prompt_placeholder(monkeypatch):
    monkeypatch.setattr(
        creative_engine,
        "_request_json",
        lambda *args, **kwargs: {"prompt_id": "12345678-1234-1234-1234-123456789abc"},
    )
    with pytest.raises(ValueError, match="placeholder"):
        creative_engine.submit_workflow(
            {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "hello"}}},
            "Tạo ảnh quảng cáo",
        )


def test_workflow_prompt_is_substituted_and_queued(monkeypatch):
    calls = []
    def fake_request(path, payload=None, timeout=10):
        calls.append((path, payload, timeout))
        return {"prompt_id": "12345678-1234-1234-1234-123456789abc"}

    monkeypatch.setattr(creative_engine, "_request_json", fake_request)
    workflow = {
        "1": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "{{PROMPT}}", "seed_note": "{{SEED}}"},
        }
    }
    result = creative_engine.submit_workflow(
        workflow, "Mặt tiền biệt thự sơn đá IHATA", "image",
    )
    assert result["status"] == "queued"
    assert result["media_kind"] == "image"
    assert calls[0][0] == "/prompt"
    assert calls[0][1]["prompt"]["1"]["inputs"]["text"] == "Mặt tiền biệt thự sơn đá IHATA"
    assert calls[0][1]["prompt"]["1"]["inputs"]["seed_note"].isdigit()
    assert workflow["1"]["inputs"]["text"] == "{{PROMPT}}"


def test_workflow_rejects_invalid_media_kind():
    with pytest.raises(ValueError, match="Loại tác vụ"):
        creative_engine.submit_workflow(
            {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{PROMPT}}"}}},
            "test", "audio",
        )


def test_history_requires_safe_prompt_id(monkeypatch):
    with pytest.raises(ValueError, match="Mã tác vụ"):
        creative_engine.get_history("../secret")



def test_list_outputs_only_returns_safe_comfyui_media(monkeypatch):
    monkeypatch.setattr(
        creative_engine,
        "get_history",
        lambda prompt_id: {
            "outputs": {
                "9": {
                    "images": [
                        {"filename": "sample.png", "subfolder": "", "type": "output"},
                        {"filename": "../escape.png", "subfolder": "", "type": "output"},
                        {"filename": "other.txt", "subfolder": "", "type": "output"},
                    ],
                    "videos": [
                        {"filename": "clip.mp4", "subfolder": "renders", "type": "output"},
                    ],
                }
            }
        },
    )
    outputs = creative_engine.list_outputs("12345678")
    assert [item["filename"] for item in outputs] == ["sample.png", "clip.mp4"]
    assert outputs[1]["media_kind"] == "video"


def test_save_output_to_media_root_imports_only_verified_output(tmp_path, monkeypatch):
    output = {
        "node_id": "9",
        "filename": "result.png",
        "subfolder": "",
        "type": "output",
        "media_kind": "image",
    }
    monkeypatch.setattr(creative_engine, "list_outputs", lambda prompt_id: [output])
    monkeypatch.setattr(
        creative_engine, "download_output",
        lambda prompt_id, selected: (b"image-bytes", "image/png"),
    )
    saved = creative_engine.save_output_to_media_root(
        "12345678", output, [tmp_path],
    )
    destination = tmp_path / saved["relative_path"]
    assert destination.read_bytes() == b"image-bytes"
    assert saved["size_bytes"] == len(b"image-bytes")


def test_save_output_to_media_root_rejects_unverified_descriptor(tmp_path, monkeypatch):
    monkeypatch.setattr(creative_engine, "list_outputs", lambda prompt_id: [])
    with pytest.raises(ValueError, match="không thuộc"):
        creative_engine.save_output_to_media_root(
            "12345678", {"filename": "../../outside.png"}, [tmp_path],
        )
