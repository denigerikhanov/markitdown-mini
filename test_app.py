import io
import zipfile
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import app

client = TestClient(app)


def test_index_serves_html() -> None:
    res = client.get("/")
    assert res.status_code == 200
    assert "MarkItDown" in res.text
    assert "GitHub" in res.text


def test_convert_html_to_markdown() -> None:
    html = b"<html><body><h1>Report</h1><p>Hello <b>world</b>.</p></body></html>"
    res = client.post("/convert", files={"file": ("report.html", html, "text/html")})
    assert res.status_code == 200
    body = res.json()
    assert body["filename"] == "report.md"
    assert "# Report" in body["markdown"]
    assert "**world**" in body["markdown"]


def test_rejects_empty_file() -> None:
    res = client.post("/convert", files={"file": ("empty.txt", b"", "text/plain")})
    assert res.status_code == 400


def test_rejects_invalid_url() -> None:
    res = client.post("/convert-url", json={"url": "ftp://example.com/file.pdf"})
    assert res.status_code == 400


def test_convert_github_repo_zipball() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("owner-demo-abc123/README.md", "# Demo\nHello from repo.")
        zf.writestr("owner-demo-abc123/main.py", "print('ok')\n")
        zf.writestr("owner-demo-abc123/node_modules/ignored.js", "skip")
        zf.writestr("owner-demo-abc123/logo.png", b"\x89PNG\r\n\x1a\n")
    zip_bytes = buf.getvalue()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.iter_content.return_value = [zip_bytes]
    mock_resp.raise_for_status.return_value = None

    with patch("app.requests.get", return_value=mock_resp):
        res = client.post("/convert-url", json={"url": "https://github.com/owner/demo"})

    assert res.status_code == 200
    body = res.json()
    assert body["filename"] == "owner-demo.md"
    assert "# owner/demo" in body["markdown"]
    assert "## main.py" in body["markdown"]
    assert "print('ok')" in body["markdown"]
    assert "ignored.js" not in body["markdown"]


def test_convert_video_uses_whisper_pipeline() -> None:
    fake_seg = MagicMock(start=0.0, end=2.5, text="Привет, это тест видео.")
    fake_info = MagicMock(language="ru", language_probability=0.97, duration=2.5)
    fake_model = MagicMock()
    fake_model.transcribe.return_value = ([fake_seg], fake_info)

    def fake_ffmpeg(cmd, **_kwargs):
        # Create a non-empty dummy wav file at the output path (last arg)
        with open(cmd[-1], "wb") as f:
            f.write(b"RIFF" + b"\x00" * 200)
        return MagicMock(returncode=0)

    with (
        patch("app.subprocess.run", side_effect=fake_ffmpeg),
        patch("app._get_whisper_model", return_value=fake_model),
    ):
        res = client.post("/convert", files={"file": ("clip.mp4", b"fake-mp4-data", "video/mp4")})

    assert res.status_code == 200
    body = res.json()
    assert body["filename"] == "clip.md"
    assert "Привет, это тест видео." in body["markdown"]
    assert "[00:00 — 00:02]" in body["markdown"]


def test_config_reports_stateless_limits() -> None:
    res = client.get("/config")
    assert res.status_code == 200
    cfg = res.json()
    assert cfg["stateless"] is True
    assert "max_file_mb" in cfg


def test_blocks_private_ssrf_url() -> None:
    res = client.post("/convert-url", json={"url": "http://127.0.0.1:8000/health"})
    assert res.status_code == 400


