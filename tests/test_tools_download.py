"""Tests for the download_file tool and TelegramClient.download_file."""

import io
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from telegram_mcp_kit.client import TelegramClient
from telegram_mcp_kit.tools._base import apply_read_only, mcp
from telegram_mcp_kit.tools.files import MAX_DOWNLOAD_BYTES, download_file

SETTINGS = "telegram_mcp_kit.config.settings"
TOKEN = "123:SECRET"


@pytest.fixture()
def download_dir(monkeypatch, tmp_path):
    path = tmp_path / "downloads"
    monkeypatch.setattr(f"{SETTINGS}.telegram_download_dir", str(path))
    return path


@pytest.fixture()
def use_transport(monkeypatch):
    """Install a real TelegramClient whose HTTP requests go to *handler*."""

    def install(handler):
        client = TelegramClient(TOKEN)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr("telegram_mcp_kit.tools._base._client", client)

    return install


def serve(file_response, file_path="documents/file_1.pdf"):
    """Answer getFile with *file_path* and the file request with *file_response*."""

    def handler(request):
        if request.url.path == f"/bot{TOKEN}/getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": file_path}})
        assert request.url.path == f"/file/bot{TOKEN}/{file_path}"
        if isinstance(file_response, Exception):
            raise file_response
        return file_response

    return handler


async def test_saves_file_without_exposing_token(use_transport, download_dir):
    use_transport(serve(httpx.Response(200, content=b"data")))
    result = await download_file("abc")
    path = Path(result.path)
    assert path.parent == download_dir.resolve()
    assert path.name.endswith("_file_1.pdf")
    assert path.read_bytes() == b"data"
    assert result.size == 4
    assert TOKEN not in result.model_dump_json()


async def test_same_file_twice_does_not_overwrite(use_transport, download_dir):
    use_transport(serve(httpx.Response(200, content=b"data")))
    assert (await download_file("abc")).path != (await download_file("abc")).path


async def test_disabled_without_directory(mock_client, monkeypatch):
    monkeypatch.setattr(f"{SETTINGS}.telegram_download_dir", "")
    with pytest.raises(ToolError, match="TELEGRAM_DOWNLOAD_DIR"):
        await download_file("abc")
    mock_client.get_file.assert_not_awaited()


@pytest.mark.parametrize("remote", ["../../etc/passwd", "a/..", "..\\..\\x", "a/\x00b", "a/", "/x"])
async def test_name_cannot_leave_directory(mock_client, download_dir, remote):
    mock_client.get_file.return_value = {"file_path": remote}
    mock_client.download_file.return_value = 1
    path = Path((await download_file("abc")).path)
    assert path.resolve().parent == download_dir.resolve()


async def test_reported_size_over_limit(mock_client, download_dir):
    mock_client.get_file.return_value = {"file_path": "a", "file_size": MAX_DOWNLOAD_BYTES + 1}
    with pytest.raises(ToolError, match="larger"):
        await download_file("abc")
    mock_client.download_file.assert_not_awaited()


async def test_actual_size_over_limit_removes_partial_file(
    use_transport, download_dir, monkeypatch
):
    monkeypatch.setattr("telegram_mcp_kit.tools.files.MAX_DOWNLOAD_BYTES", 3)
    use_transport(serve(httpx.Response(200, content=b"data")))
    with pytest.raises(ToolError, match="larger"):
        await download_file("abc")
    assert list(download_dir.iterdir()) == []


async def test_missing_file_path(mock_client, download_dir):
    mock_client.get_file.return_value = {"file_id": "abc"}
    with pytest.raises(ToolError, match="file_path"):
        await download_file("abc")


async def test_http_error_leaves_no_file(use_transport, download_dir):
    use_transport(serve(httpx.Response(404)))
    with pytest.raises(ToolError, match="404"):
        await download_file("abc")
    assert list(download_dir.iterdir()) == []


async def test_network_error_does_not_expose_token(use_transport, download_dir):
    use_transport(serve(httpx.ConnectError(f"failed: /file/bot{TOKEN}/x")))
    with pytest.raises(ToolError, match="network error") as exc_info:
        await download_file("abc")
    assert TOKEN not in str(exc_info.value)


async def test_dry_run_writes_nothing(mock_client, download_dir, monkeypatch):
    monkeypatch.setattr(f"{SETTINGS}.telegram_dry_run", True)
    mock_client.get_file.return_value = {"file_path": "a.txt", "file_size": 5}
    result = await download_file("abc")
    assert result.dry_run and result.size == 5
    mock_client.download_file.assert_not_awaited()
    assert not download_dir.exists()


def test_removed_in_read_only_mode(monkeypatch):
    server = MCPServer("t")
    server.tool()(download_file)
    monkeypatch.setattr(f"{SETTINGS}.telegram_read_only", True)
    assert apply_read_only(server) == ["download_file"]


async def test_failed_flush_on_close_removes_partial_file(
    use_transport, download_dir, monkeypatch
):
    class FullDisk(io.FileIO):
        def write(self, data):
            raise OSError("No space left on device")

    monkeypatch.setattr(
        "telegram_mcp_kit.client.open",
        lambda path, mode, opener: io.BufferedWriter(FullDisk(path, "x")),
        raising=False,
    )
    use_transport(serve(httpx.Response(200, content=b"data")))
    with pytest.raises(OSError, match="No space"):
        await download_file("abc")
    assert list(download_dir.iterdir()) == []


async def test_file_is_private(use_transport, download_dir):
    use_transport(serve(httpx.Response(200, content=b"data")))
    path = Path((await download_file("abc")).path)
    assert path.stat().st_mode & 0o077 == 0
    assert download_dir.stat().st_mode & 0o077 == 0


async def test_special_characters_in_remote_path(use_transport, download_dir):
    use_transport(serve(httpx.Response(200, content=b"data"), file_path="documents/a #1?.pdf"))
    assert (await download_file("abc")).size == 4


async def test_mcp_client_sees_why_download_is_refused(mock_client, monkeypatch):
    monkeypatch.setattr(f"{SETTINGS}.telegram_download_dir", "")
    async with Client(mcp) as client:
        result = await client.call_tool("download_file", {"file_id": "abc"})
    assert result.is_error
    assert "TELEGRAM_DOWNLOAD_DIR" in result.content[0].text


@pytest.mark.parametrize("tool_name", ["get_file_info", "download_file"])
async def test_network_error_through_mcp_does_not_log_token(
    use_transport, download_dir, caplog, tool_name
):
    def handler(request):
        if tool_name == "download_file" and request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "a"}})
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    use_transport(handler)
    async with Client(mcp) as client:
        result = await client.call_tool(tool_name, {"file_id": "abc"})
    assert result.is_error
    assert TOKEN not in result.content[0].text
    assert TOKEN not in caplog.text
