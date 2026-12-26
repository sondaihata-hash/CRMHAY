"""Read-only index for administrator-configured local marketing media folders."""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

ALLOWED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
    ".mp4", ".mov", ".webm", ".m4v",
}
MAX_FILES = 500
SAMPLE_CODE_RE = re.compile(
    r"\b(?:IB\s*\d{2}\s*[-_ ]?\s*\d{3}|R\s*\d{2}\s*[-_ ]?\s*\d{3})\b",
    re.IGNORECASE,
)


def configured_media_roots(value: str | None = None) -> list[Path]:
    """Resolve only explicitly configured roots; never accept paths from requests."""
    raw = os.environ.get("CRM_MARKETING_MEDIA_ROOTS", "") if value is None else value
    if value is None and not raw and os.name == "nt":
        raw = "E:\\HAY DÙNG"
    roots = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        path = Path(item).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved.is_dir():
            roots.append(resolved)
    return roots


def _normalized(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    without_marks = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", without_marks).strip()


def classify_media(relative_path: str, media_type: str) -> dict:
    """Infer labels from nested folder/file names without opening media files."""
    parts = [part for part in Path(relative_path).parts if part not in (".", "..")]
    searchable = " ".join(parts)
    normalized = _normalized(searchable)

    brand = None
    if re.search(r"\bihata\b", normalized):
        brand = "IHATA"
    elif re.search(r"\brosarock\b", normalized):
        brand = "ROSAROCK"

    sample_code = None
    match = SAMPLE_CODE_RE.search(searchable)
    if match:
        sample_code = re.sub(r"\s+", " ", match.group(0).upper())
        sample_code = re.sub(r"[-_]+", " ", sample_code)
        sample_code = re.sub(r"\s+", " ", sample_code).strip()

    category = "image" if media_type == "image" else "video"
    if any(word in normalized for word in ("thi cong", "construction")):
        category = "construction"
    elif any(word in normalized for word in ("cong trinh", "du an", "project")):
        category = "project"
    elif any(word in normalized for word in ("catalogue", "catalog", "brochure")):
        category = "catalogue"
    elif any(word in normalized for word in ("mau son", "sample", "swatch", "ma mau")):
        category = "product_sample"
    elif any(word in normalized for word in ("quang cao", "advert", "marketing", "promo")):
        category = "advertising"
    elif media_type == "video":
        category = "video"

    return {
        "brand": brand,
        "sample_code": sample_code,
        "category": category,
        "folder_path": Path(*parts[:-1]).as_posix() if len(parts) > 1 else "",
    }


def scan_media_roots(roots: list[Path], limit: int = MAX_FILES) -> list[dict]:
    """Return safe metadata only. Never modify, copy, or expose absolute paths."""
    results: list[dict] = []
    bounded_limit = max(1, min(int(limit), MAX_FILES))
    for root_index, root in enumerate(roots):
        try:
            safe_root = root.resolve(strict=True)
            if not safe_root.is_dir():
                continue
            for current, dirs, files in os.walk(safe_root, followlinks=False):
                current_path = Path(current)
                dirs[:] = sorted(
                    name for name in dirs
                    if not (current_path / name).is_symlink()
                )
                for name in sorted(files):
                    candidate = current_path / name
                    if candidate.suffix.lower() not in ALLOWED_EXTENSIONS:
                        continue
                    try:
                        if candidate.is_symlink():
                            continue
                        resolved = candidate.resolve(strict=True)
                        resolved.relative_to(safe_root)
                        if not resolved.is_file():
                            continue
                        stat = resolved.stat()
                        if stat.st_size <= 0:
                            continue
                    except (OSError, RuntimeError, ValueError):
                        continue
                    relative = resolved.relative_to(safe_root).as_posix()
                    media_type = "image" if resolved.suffix.lower() in {
                        ".jpg", ".jpeg", ".png", ".webp", ".gif"
                    } else "video"
                    results.append({
                        "name": resolved.name,
                        "relative_path": relative,
                        "extension": resolved.suffix.lower(),
                        "media_type": media_type,
                        **classify_media(relative, media_type),
                        "size_bytes": stat.st_size,
                        "modified_at": int(stat.st_mtime),
                        "root_index": root_index,
                    })
                    if len(results) >= bounded_limit:
                        return results
        except (OSError, RuntimeError):
            continue
    return results
