import subprocess

import pytest

import video_builder


def test_build_slideshow_renders_selected_images_and_fade(tmp_path, monkeypatch):
    image_a = tmp_path / "IHATA" / "sample-a.jpg"
    image_b = tmp_path / "ROSAROCK" / "sample-b.png"
    image_a.parent.mkdir(parents=True)
    image_b.parent.mkdir(parents=True)
    image_a.write_bytes(b"image-a")
    image_b.write_bytes(b"image-b")
    monkeypatch.setattr(video_builder.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    captured = {}
    def fake_run(command, **kwargs):
        captured["command"] = command
        output = command[-1]
        with open(output, "wb") as handle:
            handle.write(b"mp4-output")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(video_builder.subprocess, "run", fake_run)
    result = video_builder.build_slideshow(
        [
            {"root_index": 0, "relative_path": "IHATA/sample-a.jpg"},
            {"root_index": 0, "relative_path": "ROSAROCK/sample-b.png"},
        ],
        [tmp_path],
        aspect="square",
        seconds_per_scene=4,
    )
    assert result["scene_count"] == 2
    assert result["resolution"] == "1080x1080"
    assert result["duration_seconds"] == 7.5
    assert (tmp_path / result["relative_path"]).read_bytes() == b"mp4-output"
    assert "xfade=transition=fade" in captured["command"][captured["command"].index("-filter_complex") + 1]


def test_build_slideshow_rejects_video_files(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(video_builder.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    with pytest.raises(ValueError, match="hình ảnh"):
        video_builder.build_slideshow(
            [{"root_index": 0, "relative_path": "clip.mp4"}],
            [tmp_path],
        )


def test_build_slideshow_requires_ffmpeg(tmp_path, monkeypatch):
    image = tmp_path / "sample.jpg"
    image.write_bytes(b"image")
    monkeypatch.setattr(video_builder.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="FFmpeg"):
        video_builder.build_slideshow(
            [{"root_index": 0, "relative_path": "sample.jpg"}],
            [tmp_path],
        )
