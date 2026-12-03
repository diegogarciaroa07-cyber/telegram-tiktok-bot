import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot


@pytest.mark.parametrize(("path", "status"), [
    ("/p/example/", 400), ("/tv/example/", 400),
    ("/stories/example/123/", 409), ("/s/example/", 409),
])
def test_only_reels_are_accepted(path, status, monkeypatch):
    network = Mock(side_effect=AssertionError("Unsupported links must not use the network"))
    monkeypatch.setattr(bot.cffi_requests, "get", network)
    monkeypatch.setattr(bot.yt_dlp, "YoutubeDL", network)
    url = "https://www.instagram.com" + path
    with bot.app_web.test_client() as client:
        assert client.post("/download", json={"url": url}).status_code == status

    message = SimpleNamespace(text=url, reply_text=AsyncMock(return_value=SimpleNamespace(
        edit_text=AsyncMock())), reply_video=AsyncMock(), reply_document=AsyncMock())
    asyncio.run(bot.procesar_enlace(SimpleNamespace(message=message), None))
    message.reply_video.assert_not_called()
    message.reply_document.assert_not_called()
    network.assert_not_called()


def test_share_redirect_must_end_at_a_reel_on_instagram(monkeypatch):
    response = SimpleNamespace(status_code=302, headers={"Location": "/reel/example/?igsh=shared"},
                               raise_for_status=Mock())
    get = Mock(return_value=response)
    monkeypatch.setattr(bot.cffi_requests, "get", get)
    shared = "https://www.instagram.com/share/reel/abc123/"
    assert bot.resolver_reel_instagram(shared) == "https://www.instagram.com/reel/example/"

    response.headers["Location"] = "https://example.com/reel/example/"
    get.reset_mock()
    with pytest.raises(bot.EnlaceReelNoValido):
        bot.resolver_reel_instagram(shared)
    get.assert_called_once()


def test_reel_file_survives_until_http_stream_closes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    media = b"test MP4 response"

    def download(url, directory):
        folder = Path(directory)
        folder.mkdir()
        path = folder / "instagram.mp4"
        path.write_bytes(media)
        return path.resolve()

    monkeypatch.setattr(bot, "descargar_instagram", download)
    with bot.app_web.test_client() as client:
        with client.post("/download", json={"url": "https://www.instagram.com/reel/example/"},
                         buffered=False) as response:
            assert response.status_code == 200
            assert response.mimetype == "video/mp4"
            assert response.headers["X-Media-Type"] == "video"
            assert next(tmp_path.glob("ig_*"), None) is not None
            assert response.data == media
        assert not list(tmp_path.glob("ig_*"))
