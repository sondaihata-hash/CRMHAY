"""Offline FFmpeg slideshow renderer for selected CRM marketing images."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from marketing_media import scan_media_roots


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
RESOLUTIONS = {
    "square": (1080, 1080),
    "landscape": (1920, 1080),
    "portrait": (1080, 1920),
}


def _resolve_selected_images(selected_media, roots):
    if not isinstance(selected_media, list) or not 1 <= len(selected_media) <= 8:
        raise ValueError("Chọn từ 1 đến 8 hình ảnh để dựng video.")
    indexed = scan_media_roots(roots)
    resolved = []
    for selection in selected_media:
        if not isinstance(selection, dict):
            raise ValueError("Danh sách media không hợp lệ.")
        try:
            root_index = int(selection.get("root_index", -1))
        except (TypeError, ValueError):
            raise ValueError("Thư mục media không hợp lệ.")
        relative = str(selection.get("relative_path") or "").strip()
        item = next((
            entry for entry in indexed
            if entry.get("root_index") == root_index
            and entry.get("relative_path") == relative
            and entry.get("media_type") == "image"
        ), None)
        if item is None or root_index < 0 or root_index >= len(roots):
            raise ValueError("Chỉ được chọn hình ảnh đang có trong thư viện media.")
        root = Path(roots[root_index]).resolve(strict=True)
        candidate = root / Path(relative)
        resolved_path = candidate.resolve(strict=True)
        resolved_path.relative_to(root)
        if candidate.is_symlink() or not resolved_path.is_file():
            raise ValueError("Tệp hình ảnh không hợp lệ.")
        resolved.append(resolved_path)
    return resolved


def build_slideshow(selected_media, roots, aspect="square", seconds_per_scene=4.0, transition=0.5):
    """Render a CPU/GPU-independent H.264 slideshow with cross-fade transitions."""
    if aspect not in RESOLUTIONS:
        raise ValueError("Tỷ lệ video không hợp lệ.")
    try:
        seconds_per_scene = float(seconds_per_scene)
        transition = float(transition)
    except (TypeError, ValueError):
        raise ValueError("Thời lượng cảnh không hợp lệ.")
    if not 2 <= seconds_per_scene <= 12 or not 0.2 <= transition <= 1.0:
        raise ValueError("Mỗi cảnh phải từ 2–12 giây, chuyển cảnh từ 0,2–1 giây.")
    if transition >= seconds_per_scene:
        raise ValueError("Thời gian chuyển cảnh phải ngắn hơn thời lượng cảnh.")
    ffmpeg = os.environ.get("CRM_FFMPEG_BIN") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Chưa tìm thấy FFmpeg. Cài FFmpeg và thêm ffmpeg vào PATH.")
    images = _resolve_selected_images(selected_media, roots)
    if not roots:
        raise RuntimeError("Chưa cấu hình thư mục lưu media.")
    root = Path(roots[0]).resolve(strict=True)
    target_dir = root / "AI_GENERATED"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_dir = target_dir.resolve(strict=True)
    target_dir.relative_to(root)
    width, height = RESOLUTIONS[aspect]
    fps = 25
    filter_parts = []
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    for index, path in enumerate(images):
        command.extend(["-loop", "1", "-framerate", str(fps), "-t", str(seconds_per_scene), "-i", str(path)])
        filter_parts.append(
            f"[{index}:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps={fps},format=yuv420p[v{index}]"
        )
    current = "v0"
    for index in range(1, len(images)):
        output_label = f"x{index}"
        offset = index * (seconds_per_scene - transition)
        filter_parts.append(
            f"[{current}][v{index}]xfade=transition=fade:duration={transition}:"
            f"offset={offset}[{output_label}]"
        )
        current = output_label
    command.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", f"[{current}]", "-an", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ])
    total_duration = len(images) * seconds_per_scene - (len(images) - 1) * transition
    command.extend(["-t", f"{total_duration:.3f}"])
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    with tempfile.TemporaryDirectory(prefix="crmhay-video-", dir=str(target_dir)) as temp_dir:
        temporary_output = Path(temp_dir) / "render.mp4"
        command.extend(["-f", "mp4", str(temporary_output)])
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=900, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("FFmpeg dựng video quá 15 phút và đã dừng an toàn.") from error
        if result.returncode != 0 or not temporary_output.is_file() or temporary_output.stat().st_size <= 0:
            detail = (result.stderr or "Không có thông tin lỗi.")[-1200:]
            raise RuntimeError("FFmpeg không dựng được video: " + detail)
        filename = f"CRMHAY_Slideshow_{stamp}.mp4"
        destination = target_dir / filename
        if destination.exists():
            raise RuntimeError("Tên tệp video đã tồn tại. Vui lòng thử lại.")
        shutil.copy2(temporary_output, destination)
    return {
        "filename": filename,
        "relative_path": f"AI_GENERATED/{filename}",
        "size_bytes": destination.stat().st_size,
        "duration_seconds": round(total_duration, 2),
        "scene_count": len(images),
        "resolution": f"{width}x{height}",
    }
