"""Zero-cost, local-only ComfyUI adapter for CRMHAY creative generation.

The CRM never calls a paid image/video API. ComfyUI must run on the same host.
Workflows must be exported in ComfyUI API format and contain {{PROMPT}} in
the positive text input that should receive the marketing prompt.
"""
import json
import os
from pathlib import Path
from datetime import datetime
from urllib.parse import urlencode

import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


DEFAULT_URL = "http://127.0.0.1:8188"
PROMPT_ID_RE = re.compile(r"^[a-fA-F0-9-]{8,64}$")
MAX_WORKFLOW_BYTES = 2 * 1024 * 1024


def _base_url():
    raw = os.environ.get("CRM_CREATIVE_COMFYUI_URL", DEFAULT_URL).strip().rstrip("/")
    parts = urlsplit(raw)
    if (
        parts.scheme != "http"
        or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parts.port not in (None, 8188)
        or parts.path not in ("", "/")
        or parts.query or parts.fragment or parts.username or parts.password
    ):
        raise RuntimeError(
            "ComfyUI chỉ được kết nối qua HTTP loopback tại localhost:8188."
        )
    return raw


def _request_json(path, payload=None, timeout=10):
    url = _base_url() + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="GET" if data is None else "POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise RuntimeError("Phản hồi ComfyUI vượt giới hạn cho phép.")
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "Không kết nối được ComfyUI cục bộ. Hãy chạy ComfyUI trên cùng máy CRMHAY."
        ) from error


def get_status():
    try:
        stats = _request_json("/system_stats", timeout=5)
        devices = stats.get("devices") if isinstance(stats, dict) else []
        return {
            "connected": True,
            "service": "ComfyUI local",
            "url": _base_url(),
            "device_count": len(devices) if isinstance(devices, list) else 0,
            "devices": [
                {
                    "name": str(item.get("name") or item.get("type") or "GPU")[:120],
                    "vram_total": item.get("vram_total"),
                    "vram_free": item.get("vram_free"),
                }
                for item in devices[:4] if isinstance(item, dict)
            ],
        }
    except RuntimeError as error:
        return {
            "connected": False,
            "service": "ComfyUI local",
            "url": os.environ.get("CRM_CREATIVE_COMFYUI_URL", DEFAULT_URL),
            "message": str(error),
        }


def _replace_prompt(value, prompt, seed):
    if isinstance(value, dict):
        return {key: _replace_prompt(item, prompt, seed) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_prompt(item, prompt, seed) for item in value]
    if isinstance(value, str):
        return value.replace("{{PROMPT}}", prompt).replace("{{SEED}}", str(seed))
    return value


def submit_workflow(workflow, prompt, media_kind="image"):
    if media_kind not in {"image", "video"}:
        raise ValueError("Loại tác vụ chỉ được là image hoặc video.")
    prompt = str(prompt or "").strip()
    if not prompt or len(prompt) > 4000:
        raise ValueError("Prompt phải có từ 1 đến 4.000 ký tự.")
    if not isinstance(workflow, dict) or not workflow:
        raise ValueError("Workflow ComfyUI API không hợp lệ.")
    encoded = json.dumps(workflow, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_WORKFLOW_BYTES:
        raise ValueError("Workflow vượt giới hạn 2 MB.")
    if not all(
        isinstance(node, dict)
        and isinstance(node.get("class_type"), str)
        and isinstance(node.get("inputs"), dict)
        for node in workflow.values()
    ):
        raise ValueError("Hãy dùng workflow ComfyUI đã xuất ở định dạng API.")
    if "{{PROMPT}}" not in encoded.decode("utf-8"):
        raise ValueError("Workflow phải có placeholder {{PROMPT}} trong ô prompt tích cực.")
    seed = secrets.randbelow(2**31 - 1)
    prepared = _replace_prompt(workflow, prompt, seed)
    result = _request_json("/prompt", {"prompt": prepared}, timeout=20)
    prompt_id = str(result.get("prompt_id") or "").strip()
    if not PROMPT_ID_RE.fullmatch(prompt_id):
        raise RuntimeError("ComfyUI không trả về mã tác vụ hợp lệ.")
    return {
        "prompt_id": prompt_id,
        "media_kind": media_kind,
        "status": "queued",
        "message": "Đã gửi tác vụ đến ComfyUI cục bộ. Kết quả chưa được duyệt hoặc xuất bản.",
    }


def get_history(prompt_id):
    prompt_id = str(prompt_id or "").strip()
    if not PROMPT_ID_RE.fullmatch(prompt_id):
        raise ValueError("Mã tác vụ không hợp lệ.")
    result = _request_json("/history/" + prompt_id, timeout=10)
    return result.get(prompt_id, {}) if isinstance(result, dict) else {}



def list_outputs(prompt_id):
    """Flatten completed ComfyUI output descriptors from a validated job history."""
    history = get_history(prompt_id)
    outputs = []
    nodes = history.get("outputs", {}) if isinstance(history, dict) else {}
    for node_id, node in nodes.items():
        if not isinstance(node, dict):
            continue
        for media_kind in ("images", "videos", "gifs"):
            entries = node.get(media_kind, [])
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                filename = str(entry.get("filename") or "")
                subfolder = str(entry.get("subfolder") or "")
                output_type = str(entry.get("type") or "output")
                if (
                    not filename or Path(filename).name != filename
                    or output_type not in {"output", "temp"}
                    or Path(subfolder).is_absolute()
                    or ".." in Path(subfolder).parts
                ):
                    continue
                extension = Path(filename).suffix.lower()
                allowed = {
                    ".png", ".jpg", ".jpeg", ".webp", ".gif",
                    ".mp4", ".webm", ".mov", ".m4v",
                }
                if extension not in allowed:
                    continue
                outputs.append({
                    "node_id": str(node_id),
                    "filename": filename,
                    "subfolder": subfolder,
                    "type": output_type,
                    "media_kind": "video" if extension in {".mp4", ".webm", ".mov", ".m4v"} else "image",
                })
    return outputs


def download_output(prompt_id, output):
    """Fetch one output only when its descriptor exists in this job's history."""
    prompt_id = str(prompt_id or "").strip()
    if not PROMPT_ID_RE.fullmatch(prompt_id):
        raise ValueError("Mã tác vụ không hợp lệ.")
    if not isinstance(output, dict) or output not in list_outputs(prompt_id):
        raise ValueError("Tệp đầu ra không thuộc tác vụ ComfyUI này.")
    query = urlencode({
        "filename": output["filename"],
        "subfolder": output["subfolder"],
        "type": output["type"],
    })
    request = Request(
        _base_url() + "/view?" + query,
        headers={"Accept": "application/octet-stream"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=45) as response:
            content = response.read(250 * 1024 * 1024 + 1)
            content_type = response.headers.get("Content-Type", "application/octet-stream")
        if not content or len(content) > 250 * 1024 * 1024:
            raise RuntimeError("Tệp đầu ra rỗng hoặc vượt giới hạn 250 MB.")
        return content, content_type
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Không tải được tệp từ ComfyUI local.") from error


def save_output_to_media_root(prompt_id, output, roots):
    """Copy a verified ComfyUI result into the first configured marketing media root."""
    if not roots:
        raise RuntimeError("Chưa cấu hình thư mục CRM_MARKETING_MEDIA_ROOTS.")
    root = Path(roots[0]).resolve(strict=True)
    if not root.is_dir():
        raise RuntimeError("Thư mục media gốc không hợp lệ.")
    content, content_type = download_output(prompt_id, output)
    extension = Path(output["filename"]).suffix.lower()
    allowed = {
        ".png", ".jpg", ".jpeg", ".webp", ".gif",
        ".mp4", ".webm", ".mov", ".m4v",
    }
    if extension not in allowed:
        raise ValueError("Định dạng tệp không được phép.")
    target_dir = root / "AI_GENERATED"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_dir = target_dir.resolve(strict=True)
    target_dir.relative_to(root)
    safe_id = re.sub(r"[^a-fA-F0-9-]", "", str(prompt_id))[:64]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"CRMHAY_{stamp}_{safe_id[:12]}{extension}"
    destination = target_dir / filename
    if destination.exists():
        raise RuntimeError("Tên tệp đầu ra đã tồn tại; vui lòng thử lại.")
    with destination.open("xb") as handle:
        handle.write(content)
    return {
        "filename": filename,
        "relative_path": f"AI_GENERATED/{filename}",
        "size_bytes": len(content),
        "content_type": content_type,
    }
