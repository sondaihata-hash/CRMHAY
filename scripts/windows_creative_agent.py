#!/usr/bin/env python3
"""CRMHAY Windows AI Agent: polls CRM over HTTPS and runs fixed local Ollama/ComfyUI jobs.

Configure CRM_AGENT_URL and CRM_AGENT_TOKEN in environment variables.
No inbound ports are opened. The agent accepts only fixed image-generation jobs.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

CRM_URL = os.environ.get("CRM_AGENT_URL", "").rstrip("/")
TOKEN = os.environ.get("CRM_AGENT_TOKEN", "")
OLLAMA_URL = os.environ.get("CRM_AGENT_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("CRM_AGENT_OLLAMA_MODEL", "qwen2.5:3b")
COMFY_URL = os.environ.get("CRM_AGENT_COMFY_URL", "http://127.0.0.1:8188")
CHECKPOINT = os.environ.get("CRM_AGENT_CHECKPOINT", "v1-5-pruned-emaonly-fp16.safetensors")
POLL_SECONDS = max(2, min(int(os.environ.get("CRM_AGENT_POLL_SECONDS", "5")), 60))
OUTPUT_DIR = Path(os.environ.get("CRM_AGENT_OUTPUT_DIR", "AI_GENERATED")).expanduser()
HTTP_TIMEOUT = 30


def request_json(url, payload=None, bearer=False, timeout=HTTP_TIMEOUT,
                 max_response_bytes=2 * 1024 * 1024):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if bearer:
        headers["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="GET" if data is None else "POST")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw = response.read(max_response_bytes + 1)
    if len(raw) > max_response_bytes:
        raise ValueError("Phản hồi từ CRM vượt giới hạn kích thước cho phép.")
    return json.loads(raw.decode("utf-8"))


def ollama_prompt(job):
    brief = (
        "Bạn là giám đốc sáng tạo hình ảnh quảng cáo kiến trúc tại Việt Nam. "
        "Viết một prompt tạo ảnh hoàn chỉnh hoàn toàn bằng tiếng Việt. "
        f"Thương hiệu: {job['brand']}. Tiêu đề: {job['title']}. "
        f"Chủ đề: {job['topic']}. Nội dung: {job['body']}. "
        "Mô tả công trình Việt Nam chân thực, bề mặt tường ứng dụng sơn đá trang trí, "
        "ánh sáng ban ngày tự nhiên, góc máy và bố cục quảng cáo cao cấp. "
        "Không tự tạo chữ, logo, bao bì, nhãn sản phẩm, giá bán, bảo hành, chứng nhận "
        "hoặc thông số. Không watermark, không ảnh ghép. Chỉ trả về prompt tiếng Việt."
    )
    result = request_json(
        OLLAMA_URL.rstrip("/") + "/api/generate",
        {"model": OLLAMA_MODEL, "prompt": brief, "stream": False,
         "options": {"temperature": 0.35}},
        timeout=180,
    )
    prompt = str(result.get("response") or "").strip()
    if not prompt:
        raise RuntimeError("Ollama không tạo được prompt.")
    return prompt[:4000]


def upload_reference_to_comfy(image_bytes, filename):
    boundary = "----CRMHAY" + uuid.uuid4().hex
    safe_name = Path(filename).name.replace('"', '')
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{safe_name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + image_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        COMFY_URL.rstrip("/") + "/upload/image", data=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        result = json.loads(response.read(1024 * 1024).decode("utf-8"))
    name = result.get("name")
    if not name:
        raise RuntimeError("ComfyUI không nhận được ảnh tham chiếu.")
    return {"filename": name, "subfolder": result.get("subfolder", ""),
            "type": result.get("type", "input")}


def submit_comfy(prompt, job, reference=None):
    width = int(job["size"])
    steps = int(job["steps"])
    workflow = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": CHECKPOINT}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {
            "text": "mờ, chất lượng thấp, kiến trúc méo, watermark, chữ sai, lỗi hình ảnh",
            "clip": ["1", 1]}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "CRMHAY_AGENT", "images": ["6", 0]}},
    }
    if reference:
        workflow["4"] = {"class_type": "LoadImage", "inputs": {
            "image": reference["filename"] if not reference.get("subfolder") else reference["subfolder"] + "/" + reference["filename"]}}
        workflow["8"] = {"class_type": "VAEEncode", "inputs": {
            "pixels": ["4", 0], "vae": ["1", 2]}}
        latent = ["8", 0]
        denoise = 0.35
    else:
        workflow["4"] = {"class_type": "EmptyLatentImage", "inputs": {
            "width": width, "height": width, "batch_size": 1}}
        latent = ["4", 0]
        denoise = 1.0
    workflow["5"] = {"class_type": "KSampler", "inputs": {
        "seed": int(uuid.uuid4().int % 2147483647), "steps": steps, "cfg": 5.5,
        "sampler_name": "euler", "scheduler": "normal", "denoise": denoise,
        "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
        "latent_image": latent}}
    result = request_json(COMFY_URL.rstrip("/") + "/prompt", {"prompt": workflow}, timeout=30)
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI không trả về mã tác vụ.")
    return prompt_id


def wait_for_image(prompt_id):
    deadline = time.time() + 600
    while time.time() < deadline:
        encoded = urllib.parse.quote(prompt_id, safe="")
        history = request_json(COMFY_URL.rstrip("/") + "/history/" + encoded, timeout=30)
        record = history.get(prompt_id) or {}
        outputs = record.get("outputs") or {}
        for node in outputs.values():
            for image in node.get("images") or []:
                query = urllib.parse.urlencode({
                    "filename": image["filename"],
                    "subfolder": image.get("subfolder", ""),
                    "type": image.get("type", "output"),
                })
                url = COMFY_URL.rstrip("/") + "/view?" + query
                with urllib.request.urlopen(url, timeout=60) as response:
                    content = response.read(7 * 1024 * 1024 + 1)
                if len(content) > 5 * 1024 * 1024:
                    raise RuntimeError("Ảnh vượt giới hạn tải lên 5 MB.")
                if not (content.startswith(b"\x89PNG\r\n\x1a\n") or content.startswith(b"\xff\xd8\xff")):
                    raise RuntimeError("ComfyUI trả về định dạng ảnh không hỗ trợ.")
                return content
        time.sleep(2)
    raise TimeoutError("ComfyUI không hoàn tất trong 10 phút.")


def report_failure(job_id, message):
    try:
        request_json(CRM_URL + "/api/creative-agent/jobs/" + job_id + "/fail",
                     {"message": str(message)[:450]}, bearer=True)
    except Exception:
        pass


def run_job(job):
    job_id = job["id"]
    try:
        print(f"[{job_id}] Đang tạo prompt tiếng Việt bằng Ollama…")
        prompt = ollama_prompt(job)
        reference = None
        if job.get("has_reference_image"):
            print(f"[{job_id}] Đang tải ảnh mẫu đã chọn trong bản nháp…")
            reference_data = request_json(
                CRM_URL + "/api/creative-agent/jobs/" + job_id + "/reference",
                bearer=True, timeout=60,
                # Ảnh tham chiếu tối đa 10 MB được mã hóa base64 (~13,4 MB).
                max_response_bytes=15 * 1024 * 1024,
            )
            reference_bytes = base64.b64decode(reference_data["image_base64"], validate=True)
            reference = upload_reference_to_comfy(reference_bytes, reference_data.get("filename", "reference.png"))
            print(f"[{job_id}] Chạy img2img với mức biến đổi thấp để giữ bố cục ảnh tham chiếu…")
        else:
            print(f"[{job_id}] Không có ảnh mẫu; chạy tạo ảnh từ mô tả…")
        print(f"[{job_id}] Đang tạo ảnh bằng ComfyUI…")
        prompt_id = submit_comfy(prompt, job, reference)
        image = wait_for_image(prompt_id)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        local_path = OUTPUT_DIR / f"crmhay_{job_id}.png"
        local_path.write_bytes(image)
        print(f"[{job_id}] Đang gửi ảnh về CRMHAY…")
        request_json(
            CRM_URL + "/api/creative-agent/jobs/" + job_id + "/complete",
            {"image_base64": base64.b64encode(image).decode("ascii")},
            bearer=True, timeout=90,
        )
        print(f"[{job_id}] Hoàn tất. Bản sao cục bộ: {local_path}")
    except Exception as exc:
        print(f"[{job_id}] Thất bại: {type(exc).__name__}: {exc}")
        report_failure(job_id, f"{type(exc).__name__}: {exc}")


def main():
    if not CRM_URL.startswith("https://"):
        raise SystemExit("CRM_AGENT_URL bắt buộc phải là HTTPS.")
    if len(TOKEN) < 40:
        raise SystemExit("CRM_AGENT_TOKEN chưa được cấu hình hoặc không hợp lệ.")
    if not COMFY_URL.startswith("http://127.0.0.1:") and not COMFY_URL.startswith("http://localhost:"):
        raise SystemExit("ComfyUI chỉ được phép kết nối loopback trên máy Windows.")
    if not OLLAMA_URL.startswith("http://127.0.0.1:") and not OLLAMA_URL.startswith("http://localhost:"):
        raise SystemExit("Ollama chỉ được phép kết nối loopback trên máy Windows.")
    print("CRMHAY Windows AI Agent đã khởi động. Không mở cổng inbound.")
    while True:
        try:
            result = request_json(CRM_URL + "/api/creative-agent/next", bearer=True)
            job = result.get("job")
            if job:
                run_job(job)
            else:
                time.sleep(POLL_SECONDS)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise SystemExit("CRM từ chối khóa Agent. Hãy cấp lại khóa trong CRM.")
            print(f"Lỗi HTTP khi kết nối CRM: {exc.code}")
            time.sleep(15)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"Chưa kết nối được dịch vụ: {type(exc).__name__}")
            time.sleep(15)


if __name__ == "__main__":
    main()
