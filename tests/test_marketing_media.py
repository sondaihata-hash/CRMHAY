import os
from pathlib import Path

from marketing_media import configured_media_roots, scan_media_roots


def test_scan_returns_only_supported_media_metadata(tmp_path):
    (tmp_path / "sample.jpg").write_bytes(b"image")
    (tmp_path / "clip.mp4").write_bytes(b"video")
    (tmp_path / "notes.txt").write_text("ignore")
    rows = scan_media_roots([tmp_path])
    assert [row["name"] for row in rows] == ["clip.mp4", "sample.jpg"]
    assert all("absolute" not in str(row).lower() for row in rows)
    assert {row["media_type"] for row in rows} == {"image", "video"}


def test_scan_does_not_follow_symlinked_files_or_directories(tmp_path):
    root = tmp_path / "media"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.jpg").write_bytes(b"secret")
    (root / "linked.jpg").symlink_to(outside / "secret.jpg")
    (root / "linked-dir").symlink_to(outside, target_is_directory=True)
    assert scan_media_roots([root]) == []


def test_configured_roots_ignore_missing_and_non_directories(tmp_path):
    valid = tmp_path / "valid"
    valid.mkdir()
    file_path = tmp_path / "file.txt"
    file_path.write_text("x")
    roots = configured_media_roots(os.pathsep.join([
        str(valid), str(tmp_path / "missing"), str(file_path)
    ]))
    assert roots == [valid.resolve()]


def test_scan_limit_is_bounded(tmp_path):
    for index in range(5):
        (tmp_path / f"{index}.png").write_bytes(b"x")
    assert len(scan_media_roots([tmp_path], limit=2)) == 2
    assert len(scan_media_roots([tmp_path], limit=99999)) == 5


def test_nested_folder_metadata_identifies_brand_sample_and_category(tmp_path):
    sample = tmp_path / "IHATA" / "IB24 302" / "Hinh anh mau son"
    sample.mkdir(parents=True)
    (sample / "mat-tien.jpg").write_bytes(b"image")
    construction = tmp_path / "ROSAROCK" / "R26 036" / "Cong trinh" / "Video"
    construction.mkdir(parents=True)
    (construction / "thi-cong.mp4").write_bytes(b"video")

    rows = scan_media_roots([tmp_path])
    by_name = {row["name"]: row for row in rows}

    assert by_name["mat-tien.jpg"]["brand"] == "IHATA"
    assert by_name["mat-tien.jpg"]["sample_code"] == "IB24 302"
    assert by_name["mat-tien.jpg"]["category"] == "product_sample"
    assert by_name["mat-tien.jpg"]["folder_path"] == "IHATA/IB24 302/Hinh anh mau son"

    assert by_name["thi-cong.mp4"]["brand"] == "ROSAROCK"
    assert by_name["thi-cong.mp4"]["sample_code"] == "R26 036"
    assert by_name["thi-cong.mp4"]["category"] == "construction"


def test_vietnamese_accents_are_normalized_for_folder_classification(tmp_path):
    sample = tmp_path / "IHATA" / "IB24 303" / "Hình ảnh mẫu sơn"
    sample.mkdir(parents=True)
    (sample / "mau.png").write_bytes(b"image")
    row = scan_media_roots([tmp_path])[0]
    assert row["category"] == "product_sample"
    assert row["brand"] == "IHATA"
    assert row["sample_code"] == "IB24 303"
