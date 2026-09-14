"""Built-in local models (SPEC-v3 §30, §31): engine install, downloads, models, the server pool.

Everything is offline. GitHub and Hugging Face are faked through the one HTTP seam
(``localengine.open_stream``); llama-server is ``tests/fake_llama_server.py`` started
through ``local_server_binary`` on free ports from ``local_port`` upwards — several at
once for the pool tests. Every test that starts fake servers stops them again (the
``engine`` fixture kills anything left).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
import time
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentdesk import config, db, store
from agentdesk.events import bus
from agentdesk.providers import catalog, pricing, registry, tiers
from agentdesk.providers.base import ProviderError
from agentdesk.providers.local_provider import LocalProvider
from agentdesk.runtime import approvals, localengine, operate, prompts, tools

SCRIPT = Path(__file__).with_name("fake_llama_server.py")
CHUNK = 1024


# --------------------------------------------------------------------------- #
# Fixtures & helpers
# --------------------------------------------------------------------------- #


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def engine(data_dir: Path) -> Iterator[int]:
    """A clean engine: the fake llama-server as the binary, on a free first port.

    The memory budget is explicit (the default — 70 % of this machine's RAM — may fit a
    single instance with the 8192-token KV estimate), so the pool tests set their own.
    """
    localengine.reset()
    port = free_port()
    config.update_settings(
        {
            "local_server_binary": f"{sys.executable} {SCRIPT}",
            "local_port": port,
            "local_idle_stop_minutes": 30,
            "local_auto_start": True,
            "local_max_downloads": 2,
            "local_max_servers": 0,
            "local_memory_budget_gb": 64.0,
            "local_admission_timeout": 120,
            "default_model": "mock:mock",
            "approval_mode": "off",
        }
    )
    catalog.reset_cache()
    yield port
    localengine.reset()
    catalog.reset_cache()


def instance(model: str) -> localengine.ServerInstance:
    """The pool's instance for ``model`` (the tests look at its argv and process)."""
    found = localengine._servers.get(model)  # noqa: SLF001 - white-box on purpose
    assert found is not None, f"no instance for {model}"
    return found


def running_models() -> list[str]:
    return [s["model"] for s in localengine.servers() if s["status"] == "running"]


def make_model(name: str = "tiny", size: int = 4096) -> Path:
    path = localengine.models_dir() / f"{name}.gguf"
    path.write_bytes(b"GGUF" + b"\0" * max(0, size - 4))
    catalog.reset_cache()
    return path


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class FakeWeb:
    """In-memory GitHub + Hugging Face behind ``localengine.open_stream``."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        #: url -> raise a connection error once this many bytes were sent
        self.fail_after: dict[str, int] = {}
        self.delay = 0.0
        self.ignore_range = False

    async def open_stream(
        self, url: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        headers = dict(headers or {})
        self.requests.append((url, headers))
        data = self.files.get(url)
        if data is None:
            return 404, {"content-length": "0"}, self._body(b"", url)
        wanted = headers.get("Range")
        if wanted and not self.ignore_range:
            start = int(wanted.split("=", 1)[1].rstrip("-"))
            if start >= len(data):
                return 416, {"content-range": f"bytes */{len(data)}"}, self._body(b"", url)
            rest = data[start:]
            return (
                206,
                {"content-length": str(len(rest)), "content-range": f"bytes {start}-{len(data) - 1}/{len(data)}"},
                self._body(rest, url),
            )
        return 200, {"content-length": str(len(data))}, self._body(data, url)

    async def _body(self, data: bytes, url: str) -> AsyncIterator[bytes]:
        limit = self.fail_after.get(url)
        sent = 0
        for start in range(0, len(data), CHUNK):
            piece = data[start : start + CHUNK]
            if limit is not None and sent + len(piece) > limit:
                raise ConnectionError("connection reset by peer")
            if self.delay:
                await asyncio.sleep(self.delay)
            yield piece
            sent += len(piece)


@pytest.fixture()
def web(monkeypatch: pytest.MonkeyPatch) -> FakeWeb:
    fake = FakeWeb()
    monkeypatch.setattr(localengine, "open_stream", fake.open_stream)
    return fake


def hf(repo: str, file: str) -> str:
    return localengine.hf_file_url(repo, file)


def engine_zip() -> bytes:
    """A release zip whose ``build/bin/llama-server`` is a shim around the fake server."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("build/bin/llama-server", f'#!/bin/sh\nexec "{sys.executable}" "{SCRIPT}" "$@"\n')
        archive.writestr("build/bin/libllama.so", "not really a library")
        archive.writestr("build/bin/llama-cli", "#!/bin/sh\n")
    return buffer.getvalue()


def publish_release(web: FakeWeb, tag: str = "b7000", *, matching: bool = True) -> str:
    """Register a release JSON (and its zip) with the fake GitHub; returns the asset URL."""
    pattern = localengine.asset_patterns()[0]
    asset = f"llama-{tag}-bin-{pattern}.zip"
    url = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/{asset}"
    assets = [
        {
            "name": "cudart-llama-bin-win-cuda-12.4-x64.zip",
            "browser_download_url": f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/cudart.zip",
        },
        {
            "name": f"llama-{tag}-bin-win-vulkan-x64.zip",
            "browser_download_url": f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/vulkan.zip",
        },
    ]
    if matching:
        assets.append({"name": asset, "browser_download_url": url, "size": 1234})
    web.files[f"{localengine.RELEASES_API}/latest"] = json.dumps({"tag_name": tag, "assets": assets}).encode()
    web.files[url] = engine_zip()
    return url


async def wait_until(predicate: Callable[[], bool], timeout: float = 10.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def wait_until_sync(predicate: Callable[[], bool], timeout: float = 10.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def download_status(download_id: str) -> str:
    entry = localengine.get_download(download_id)
    return str(entry["status"]) if entry else "missing"


def finished(download_id: str) -> bool:
    return download_status(download_id) in ("done", "error", "cancelled")


def drain(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


# --------------------------------------------------------------------------- #
# Platform, assets, engine status
# --------------------------------------------------------------------------- #


def test_platform_asset_patterns() -> None:
    assert localengine.asset_patterns({"os": "macos", "arch": "arm64"}) == ["macos-arm64"]
    assert localengine.asset_patterns({"os": "macos", "arch": "x64"}) == ["macos-x64"]
    assert localengine.asset_patterns({"os": "linux", "arch": "x64"}) == ["ubuntu-x64"]
    assert localengine.asset_patterns({"os": "linux", "arch": "arm64"}) == ["ubuntu-arm64"]
    assert localengine.asset_patterns({"os": "windows", "arch": "x64"}) == ["win-cpu-x64", "win-avx2-x64", "win-x64"]
    assert localengine.asset_patterns({"os": "linux", "arch": "riscv64"}) == []

    info = localengine.platform_info()
    assert info["os"] in ("macos", "linux", "windows")
    assert info["arch"]

    assert localengine.asset_matches("llama-b6000-bin-ubuntu-x64.zip", "ubuntu-x64")
    assert not localengine.asset_matches("llama-b6000-bin-ubuntu-x64.tar.gz", "ubuntu-x64")
    assert not localengine.asset_matches("cudart-llama-bin-win-cuda-12.4-x64.zip", "win-x64")
    assert not localengine.asset_matches("llama-b6000-bin-win-cuda-12.4-x64.zip", "win-x64")

    assets = [
        {"name": "llama-b1-bin-win-avx2-x64.zip"},
        {"name": "llama-b1-bin-win-cpu-x64.zip"},
        {"name": "llama-b1-bin-macos-arm64.zip"},
    ]
    picked = localengine.pick_asset(assets, localengine.asset_patterns({"os": "windows", "arch": "x64"}))
    assert picked and picked["name"] == "llama-b1-bin-win-cpu-x64.zip"  # first pattern wins
    assert localengine.pick_asset(assets, ["ubuntu-x64"]) is None


def test_engine_status_detects_the_setting_binary(engine: int) -> None:
    status = localengine.engine_status()
    assert status["installed"] is True
    assert status["source"] == "setting"
    assert status["binary"] == f"{sys.executable} {SCRIPT}"
    assert status["installing"] is False
    assert status["install"] is None
    assert status["platform"] == localengine.platform_info()
    assert status["error"] is None
    assert status["asset"] and status["asset"].endswith(".zip")

    # A plain path works too, and a setting that names nothing real is an error.
    config.update_settings({"local_server_binary": sys.executable})
    assert localengine.engine_status()["source"] == "setting"
    config.update_settings({"local_server_binary": "/nowhere/llama-server"})
    status = localengine.engine_status()
    assert status["installed"] is False
    assert "not an executable" in status["error"]


def test_engine_status_detects_a_binary_on_path(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    config.update_settings({"local_server_binary": ""})
    monkeypatch.setattr(localengine.shutil, "which", lambda name: None)
    status = localengine.engine_status()
    assert status["installed"] is False and status["source"] is None
    assert localengine.engine_available() is False

    monkeypatch.setattr(
        localengine.shutil,
        "which",
        lambda name: "/opt/homebrew/bin/llama-server" if name == "llama-server" else None,
    )
    status = localengine.engine_status()
    assert status["installed"] is True
    assert status["source"] == "path"
    assert status["binary"] == "/opt/homebrew/bin/llama-server"


# --------------------------------------------------------------------------- #
# Engine install
# --------------------------------------------------------------------------- #


async def test_install_engine_downloads_extracts_and_writes_engine_json(engine: int, web: FakeWeb) -> None:
    config.update_settings({"local_server_binary": ""})
    url = publish_release(web, "b7000")
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        status = await localengine.install_engine()
        assert status["installing"] is True
        assert status["install"]["status"] in ("resolving", "downloading", "extracting", "done")
        assert localengine._install_task is not None  # noqa: SLF001 - the test waits for it
        await localengine._install_task  # noqa: SLF001
    finally:
        bus.unsubscribe(queue)

    binary = localengine.installed_binary_path()
    assert binary.is_file()
    assert os.access(binary, os.X_OK)
    assert (binary.parent / "libllama.so").is_file()
    meta = json.loads((localengine.engine_dir() / "engine.json").read_text())
    assert meta["version"] == "b7000"
    assert meta["asset"].endswith(".zip")
    assert meta["url"] == url
    assert meta["binary"] == str(binary)
    assert meta["installed_at"]
    assert not (localengine.engine_dir() / "downloads" / meta["asset"]).exists()  # the zip is cleaned up
    assert not (localengine.engine_dir() / "extract.tmp").exists()

    status = localengine.engine_status()
    assert status["installed"] is True
    assert status["source"] == "download"
    assert status["version"] == "b7000"
    assert status["binary"] == str(binary)
    assert status["installing"] is False
    assert status["install"]["status"] == "done"
    assert status["install"]["progress"] == 1.0
    assert status["install"]["total_bytes"] == len(web.files[url])
    assert status["asset"] == meta["asset"]

    events = drain(queue)
    installs = [e for e in events if e["type"] == "engine_install"]
    assert installs[0]["status"] == "resolving"
    assert "downloading" in [e["status"] for e in installs]
    assert "extracting" in [e["status"] for e in installs]
    assert installs[-1]["status"] == "done"
    assert any(e["type"] == "provider_connected" and e["provider"] == "local" for e in events)

    # The GitHub API call carried its Accept header; the zip came from the asset URL.
    assert web.requests[0][0] == f"{localengine.RELEASES_API}/latest"
    assert web.requests[0][1]["Accept"] == "application/vnd.github+json"
    assert web.requests[1][0] == url

    # Remove: bin/ and engine.json go, nothing else.
    removed = await localengine.remove_engine()
    assert removed["installed"] is False
    assert removed["install"] is None
    assert not binary.exists()
    assert not (localengine.engine_dir() / "engine.json").exists()


async def test_install_refuses_a_second_run_and_reports_no_matching_asset(engine: int, web: FakeWeb) -> None:
    config.update_settings({"local_server_binary": ""})
    publish_release(web, "b7001", matching=False)
    web.delay = 0.05
    await localengine.install_engine()
    with pytest.raises(localengine.LocalError) as busy:
        await localengine.install_engine()
    assert busy.value.status == 409
    await localengine._install_task  # noqa: SLF001

    status = localengine.engine_status()
    assert status["installed"] is False
    assert status["install"]["status"] == "error"
    info = localengine.platform_info()
    assert f"No prebuilt llama-server for {info['os']}/{info['arch']} in b7001" in status["error"]
    assert "cudart-llama-bin-win-cuda-12.4-x64.zip" in status["error"]
    assert "brew install llama.cpp" in status["error"]
    assert status["install"]["error"] == status["error"]


async def test_install_with_a_pasted_asset_url(engine: int, web: FakeWeb) -> None:
    config.update_settings({"local_server_binary": ""})
    url = "https://github.com/ggml-org/llama.cpp/releases/download/b7002/llama-b7002-bin-win-cuda-12.4-x64.zip"
    web.files[url] = engine_zip()
    await localengine.install_engine(url=url)
    await localengine._install_task  # noqa: SLF001
    status = localengine.engine_status()
    assert status["installed"] is True
    assert status["source"] == "download"
    assert status["version"] == "b7002"  # parsed from the asset name
    assert status["install"]["asset"] == "llama-b7002-bin-win-cuda-12.4-x64.zip"
    assert [url_ for url_, _ in web.requests] == [url]  # no GitHub API call at all

    # A specific version goes to /tags/<version>.
    tag_url = f"{localengine.RELEASES_API}/tags/b7003"
    asset = f"llama-b7003-bin-{localengine.asset_patterns()[0]}.zip"
    web.files[tag_url] = json.dumps(
        {"tag_name": "b7003", "assets": [{"name": asset, "browser_download_url": f"https://x/{asset}"}]}
    ).encode()
    web.files[f"https://x/{asset}"] = engine_zip()
    await localengine.install_engine(version="b7003")
    await localengine._install_task  # noqa: SLF001
    assert localengine.engine_status()["version"] == "b7003"


@pytest.mark.skipif(os.name == "nt", reason="the shim in the zip is a shell script")
async def test_a_reinstall_stops_a_server_running_from_the_download(engine: int, web: FakeWeb) -> None:
    """The downloaded binary is started with its folder as cwd and on the library path."""
    config.update_settings({"local_server_binary": ""})
    publish_release(web, "b7010")
    await localengine.install_engine()
    await localengine._install_task  # noqa: SLF001
    make_model("tiny")
    make_model("tiny2")
    try:
        assert await localengine.ensure_model("tiny") == f"http://127.0.0.1:{engine}"
        await localengine.ensure_model("tiny2")
        state = localengine.server_state("tiny")
        second = localengine.server_state("tiny2")
        assert state["status"] == "running" and alive(state["pid"])
        assert second["status"] == "running" and alive(second["pid"])
        assert instance("tiny").argv[0] == str(localengine.installed_binary_path())
        binary = localengine.find_binary()
        assert binary is not None and binary.source == "download"
        cwd, env = localengine._launch_env(binary)  # noqa: SLF001
        assert cwd == str(localengine.installed_binary_path().parent)
        assert env["LD_LIBRARY_PATH"].startswith(cwd)
        assert env["DYLD_LIBRARY_PATH"].startswith(cwd)

        # A reinstall stops every instance running from the downloaded binary.
        publish_release(web, "b7011")
        await localengine.install_engine()
        await localengine._install_task  # noqa: SLF001
        assert localengine.engine_status()["version"] == "b7011"
        assert localengine.server_state()["status"] == "stopped"
        assert localengine.servers() == []
        await asyncio.sleep(0.05)
        assert not alive(state["pid"]) and not alive(second["pid"])

        # …and it starts again from the new binary.
        await localengine.ensure_model("tiny")
        restarted = localengine.server_state("tiny")
        assert restarted["status"] == "running" and restarted["pid"] != state["pid"]
    finally:
        await localengine.stop_server()


def test_folder_overrides(engine: int, tmp_path: Path) -> None:
    assert localengine.engine_dir() == config.data_dir() / "engine"
    assert localengine.models_dir() == config.data_dir() / "models"
    config.update_settings({"local_engine_dir": str(tmp_path / "eng"), "local_models_dir": str(tmp_path / "mod")})
    assert localengine.engine_dir() == tmp_path / "eng" and (tmp_path / "eng").is_dir()
    assert localengine.models_dir() == tmp_path / "mod" and (tmp_path / "mod").is_dir()
    assert localengine.installed_binary_path() == tmp_path / "eng" / "bin" / localengine._binary_name()  # noqa: SLF001
    make_model("tiny")
    assert (tmp_path / "mod" / "tiny.gguf").is_file()
    assert localengine.status()["models_dir"] == str(tmp_path / "mod")


async def test_install_errors_are_recorded_not_raised(engine: int, web: FakeWeb) -> None:
    config.update_settings({"local_server_binary": ""})
    # A zip without llama-server inside.
    url = "https://example.com/empty.zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("README.md", "nothing here")
    web.files[url] = buffer.getvalue()
    await localengine.install_engine(url=url)
    await localengine._install_task  # noqa: SLF001
    status = localengine.engine_status()
    assert status["installed"] is False
    assert "does not contain llama-server" in status["error"]

    # GitHub unreachable (404 from the fake) → readable error, nothing raised.
    await localengine.install_engine()
    await localengine._install_task  # noqa: SLF001
    assert "HTTP 404" in localengine.engine_status()["error"]


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #


def test_the_catalog_ships_the_required_models(engine: int) -> None:
    ids = {entry["id"] for entry in localengine.LOCAL_CATALOG}
    assert {
        "llama-3.2-1b",
        "llama-3.2-3b",
        "llama-3.1-8b",
        "qwen2.5-7b",
        "qwen2.5-coder-7b",
        "qwen3-4b",
        "qwen3-8b",
        "gemma-3-4b",
        "phi-4-mini",
        "mistral-7b-v0.3",
        "deepseek-r1-distill-qwen-7b",
        "gpt-oss-20b",
    } <= ids
    by_id = {entry["id"]: entry for entry in localengine.LOCAL_CATALOG}
    for entry in localengine.LOCAL_CATALOG:
        assert entry["repo"].split("/")[0] in ("bartowski", "unsloth", "ggml-org", "Qwen"), entry["id"]
        assert entry["file"].endswith(".gguf")
        assert entry["size_bytes"] > 0 and entry["size_label"].endswith(("GB", "MB"))
        assert entry["hf_url"] == f"https://huggingface.co/{entry['repo']}"
        assert entry["min_ram_gb"] > 0 and entry["params"] and entry["family"] and entry["notes"]
        assert isinstance(entry["recommended"], bool)
    assert by_id["gemma-3-4b"]["mmproj"] == "mmproj-model-f16.gguf"
    assert "vision" in by_id["gemma-3-4b"]["tags"]
    assert by_id["gpt-oss-20b"]["file"] == "gpt-oss-20b-mxfp4.gguf"
    assert "reasoning" in by_id["gpt-oss-20b"]["tags"]
    assert "coder" in by_id["qwen2.5-coder-7b"]["tags"]
    for entry_id in ("llama-3.1-8b", "qwen2.5-7b", "qwen3-8b", "mistral-7b-v0.3", "phi-4-mini", "gemma-3-4b"):
        assert "tools" in by_id[entry_id]["tags"], entry_id
    assert "tools" not in by_id["deepseek-r1-distill-qwen-7b"]["tags"]

    payload = localengine.catalog_payload()
    assert [e["id"] for e in payload] == [e["id"] for e in localengine.LOCAL_CATALOG]
    assert all(e["downloaded"] is False and e["downloading"] is None for e in payload)
    assert all(e["fit"] in ("fits", "tight", "too_big", "unknown") for e in payload)
    assert localengine.catalog_entry("QWEN2.5-7B")["id"] == "qwen2.5-7b"
    assert localengine.catalog_entry("nope") is None


def test_size_labels_and_fit(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    assert localengine.size_label(4_680_000_000) == "4.7 GB"
    assert localengine.size_label(808_000_000) == "808 MB"
    assert localengine.size_label(0) == "?"

    monkeypatch.setattr(localengine, "hardware", lambda: {"ram_gb": 16.0})
    gb = 1024**3
    assert localengine.fit(8 * gb) == "fits"  # 50 %
    assert localengine.fit(10 * gb) == "tight"  # 62 %
    assert localengine.fit(14 * gb) == "too_big"
    assert localengine.fit(0) == "unknown"
    monkeypatch.setattr(localengine, "hardware", lambda: {"ram_gb": None})
    assert localengine.fit(8 * gb) == "unknown"


def test_hardware_shape(engine: int) -> None:
    localengine.forget_hardware()
    hardware = localengine.hardware()
    assert set(hardware) == {"os", "arch", "cpu_count", "ram_gb", "gpu", "gpu_name", "recommended_max_gb"}
    assert hardware["gpu"] in ("metal", "cuda", "none", "unknown")
    assert hardware["cpu_count"] and hardware["cpu_count"] >= 1
    if hardware["ram_gb"]:
        assert hardware["recommended_max_gb"] == round(hardware["ram_gb"] * 0.55)
    assert localengine.hardware() == hardware  # cached


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #


async def test_download_a_catalog_entry_end_to_end(engine: int, web: FakeWeb) -> None:
    entry = localengine.catalog_entry("qwen2.5-7b")
    assert entry is not None
    data = os.urandom(10 * CHUNK + 17)
    web.files[hf(entry["repo"], entry["file"])] = data
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        download = localengine.start_download(catalog_id="qwen2.5-7b")
        assert download["status"] in ("queued", "downloading")
        assert download["catalog_id"] == "qwen2.5-7b"
        assert download["model_id"] == "Qwen2.5-7B-Instruct-Q4_K_M"
        assert download["file"] == entry["file"]
        assert download["repo"] == entry["repo"]
        assert download["url"] == hf(entry["repo"], entry["file"])
        assert download["total_bytes"] == entry["size_bytes"]  # the catalog size until the server says
        assert download["target"] == str(localengine.models_dir() / entry["file"])
        with pytest.raises(localengine.LocalError) as duplicate:
            localengine.start_download(catalog_id="qwen2.5-7b")
        assert duplicate.value.status == 409
        await wait_until(lambda: finished(download["id"]), what="the download")
    finally:
        bus.unsubscribe(queue)

    final = localengine.get_download(download["id"])
    assert final["status"] == "done"
    assert final["progress"] == 1.0
    assert final["downloaded_bytes"] == len(data)
    assert final["total_bytes"] == len(data)  # Content-Length replaced the catalog guess
    assert final["error"] is None
    assert final["finished_at"]
    target = localengine.models_dir() / entry["file"]
    assert target.read_bytes() == data
    assert not target.with_name(target.name + ".part").exists()

    events = drain(queue)
    progress = [e for e in events if e["type"] == "model_download" and e["id"] == download["id"]]
    statuses = [e["status"] for e in progress]
    assert statuses[0] == "queued"
    assert "downloading" in statuses
    assert statuses[-1] == "done"
    assert progress[-1]["progress"] == 1.0
    assert any(e["type"] == "provider_connected" and e["provider"] == "local" for e in events)

    models = localengine.list_models()
    assert [m["id"] for m in models] == ["Qwen2.5-7B-Instruct-Q4_K_M"]
    assert models[0]["catalog_id"] == "qwen2.5-7b"
    assert models[0]["name"] == "Qwen2.5 7B Instruct"
    assert models[0]["tags"] == ["tools"]
    assert models[0]["quant"] == "Q4_K_M"
    assert models[0]["params"] == "7B"
    assert localengine.catalog_payload()[[e["id"] for e in localengine.LOCAL_CATALOG].index("qwen2.5-7b")][
        "downloaded"
    ]
    # A second download of a file that is already there is refused too.
    with pytest.raises(localengine.LocalError) as again:
        localengine.start_download(catalog_id="qwen2.5-7b")
    assert again.value.status == 409


async def test_download_resumes_with_a_range_header(engine: int, web: FakeWeb) -> None:
    data = os.urandom(8 * CHUNK)
    url = hf("someone/Some-Model-GGUF", "Some-Model-Q4_K_M.gguf")
    web.files[url] = data
    web.fail_after[url] = 3 * CHUNK  # the connection drops after three chunks

    first = localengine.start_download(repo="someone/Some-Model-GGUF", file="Some-Model-Q4_K_M.gguf")
    await wait_until(lambda: finished(first["id"]), what="the failing download")
    state = localengine.get_download(first["id"])
    assert state["status"] == "error"
    assert "connection reset" in state["error"]
    part = localengine.models_dir() / "Some-Model-Q4_K_M.gguf.part"
    assert part.is_file() and part.stat().st_size == 3 * CHUNK
    assert state["downloaded_bytes"] == 3 * CHUNK
    assert "Range" not in web.requests[0][1]

    web.fail_after.clear()
    second = localengine.start_download(repo="someone/Some-Model-GGUF", file="Some-Model-Q4_K_M.gguf")
    await wait_until(lambda: finished(second["id"]), what="the resumed download")
    assert web.requests[-1][1]["Range"] == f"bytes={3 * CHUNK}-"
    state = localengine.get_download(second["id"])
    assert state["status"] == "done"
    assert state["total_bytes"] == len(data)
    assert not part.exists()
    assert (localengine.models_dir() / "Some-Model-Q4_K_M.gguf").read_bytes() == data

    # A server that ignores Range (answers 200) restarts the file from scratch.
    url2 = hf("someone/Other-GGUF", "Other-Q4_K_M.gguf")
    web.files[url2] = data
    web.fail_after[url2] = 2 * CHUNK
    third = localengine.start_download(url=url2)
    await wait_until(lambda: finished(third["id"]), what="the third download")
    assert download_status(third["id"]) == "error"
    web.fail_after.clear()
    web.ignore_range = True
    fourth = localengine.start_download(url=url2)
    await wait_until(lambda: finished(fourth["id"]), what="the fourth download")
    assert download_status(fourth["id"]) == "done"
    assert (localengine.models_dir() / "Other-Q4_K_M.gguf").read_bytes() == data


async def test_a_404_names_the_repo_and_file(engine: int, web: FakeWeb) -> None:
    download = localengine.start_download(repo="bartowski/Nope-GGUF", file="Nope-Q4_K_M.gguf")
    await wait_until(lambda: finished(download["id"]), what="the 404")
    state = localengine.get_download(download["id"])
    assert state["status"] == "error"
    assert state["error"] == "bartowski/Nope-GGUF has no file Nope-Q4_K_M.gguf — open the repo and use Custom download"
    assert not (localengine.models_dir() / "Nope-Q4_K_M.gguf").exists()

    plain = localengine.start_download(url="https://example.com/files/Thing-Q4_K_M.gguf")
    await wait_until(lambda: finished(plain["id"]), what="the plain 404")
    assert "HTTP 404" in localengine.get_download(plain["id"])["error"]


async def test_cancel_keeps_the_part_file(engine: int, web: FakeWeb) -> None:
    data = os.urandom(40 * CHUNK)
    url = hf("someone/Slow-GGUF", "Slow-Q4_K_M.gguf")
    web.files[url] = data
    web.delay = 0.02
    download = localengine.start_download(url=url)
    part = localengine.models_dir() / "Slow-Q4_K_M.gguf.part"
    await wait_until(lambda: part.exists() and part.stat().st_size >= 2 * CHUNK, what="some bytes")
    cancelled = await localengine.cancel_download(download["id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["finished_at"]
    assert part.is_file() and 0 < part.stat().st_size < len(data)
    assert not (localengine.models_dir() / "Slow-Q4_K_M.gguf").exists()
    assert localengine.get_download(download["id"])["status"] == "cancelled"

    with pytest.raises(localengine.LocalError) as missing:
        await localengine.cancel_download("nope")
    assert missing.value.status == 404

    web.delay = 0.0
    retry = localengine.start_download(url=url)
    await wait_until(lambda: finished(retry["id"]), what="the retry")
    assert download_status(retry["id"]) == "done"
    assert "Range" in web.requests[-1][1]
    assert (localengine.models_dir() / "Slow-Q4_K_M.gguf").read_bytes() == data


async def test_downloads_queue_beyond_the_limit(engine: int, web: FakeWeb) -> None:
    config.update_settings({"local_max_downloads": 1})
    web.delay = 0.02
    urls = [hf("someone/Q-GGUF", f"Q{i}-Q4_K_M.gguf") for i in range(3)]
    for url in urls:
        web.files[url] = os.urandom(6 * CHUNK)
    first = localengine.start_download(url=urls[0])
    second = localengine.start_download(url=urls[1])
    third = localengine.start_download(url=urls[2])
    assert download_status(first["id"]) == "downloading"
    assert download_status(second["id"]) == "queued"
    assert download_status(third["id"]) == "queued"
    assert [d["id"] for d in localengine.downloads()] == [first["id"], second["id"], third["id"]]

    # Cancelling a queued one never starts it; the next in line starts when a slot frees.
    assert (await localengine.cancel_download(third["id"]))["status"] == "cancelled"
    await wait_until(lambda: download_status(second["id"]) == "downloading", what="the second to start")
    assert download_status(first["id"]) == "done"
    await wait_until(lambda: finished(second["id"]), what="the second download")
    assert download_status(second["id"]) == "done"
    assert download_status(third["id"]) == "cancelled"
    assert not (localengine.models_dir() / "Q2-Q4_K_M.gguf.part").exists()


async def test_download_request_forms_and_validation(engine: int, web: FakeWeb) -> None:
    with pytest.raises(localengine.LocalError) as nothing:
        localengine.start_download()
    assert nothing.value.status == 400
    with pytest.raises(localengine.LocalError) as half:
        localengine.start_download(repo="a/b")
    assert half.value.status == 400
    with pytest.raises(localengine.LocalError) as unknown:
        localengine.start_download(catalog_id="nope")
    assert unknown.value.status == 404
    with pytest.raises(localengine.LocalError) as not_gguf:
        localengine.start_download(url="https://example.com/model.safetensors")
    assert not_gguf.value.status == 400
    with pytest.raises(localengine.LocalError) as scheme:
        localengine.start_download(url="ftp://example.com/model.gguf")
    assert scheme.value.status == 400

    # repo + file → the Hugging Face resolve URL; url → the repo is parsed when it is HF.
    url = hf("unsloth/Phi-4-mini-instruct-GGUF", "Phi-4-mini-instruct-Q4_K_M.gguf")
    web.files[url] = os.urandom(CHUNK)
    by_repo = localengine.start_download(repo="unsloth/Phi-4-mini-instruct-GGUF", file="Phi-4-mini-instruct-Q4_K_M.gguf")
    assert by_repo["url"] == url
    assert by_repo["catalog_id"] is None  # not asked for by catalog id, even though it is in it
    await wait_until(lambda: finished(by_repo["id"]), what="the repo download")
    assert download_status(by_repo["id"]) == "done"
    # …and once on disk the catalog recognises it.
    listed = localengine.list_models()
    assert listed[0]["catalog_id"] == "phi-4-mini" and "tools" in listed[0]["tags"]

    url2 = hf("someone/X-GGUF", "X-Q8_0.gguf")
    web.files[url2] = os.urandom(CHUNK)
    by_url = localengine.start_download(url=url2)
    assert by_url["repo"] == "someone/X-GGUF"
    assert by_url["file"] == "X-Q8_0.gguf"
    assert by_url["model_id"] == "X-Q8_0"
    await wait_until(lambda: finished(by_url["id"]), what="the url download")
    assert download_status(by_url["id"]) == "done"


async def test_a_catalog_entry_with_a_projector_downloads_the_companion(engine: int, web: FakeWeb) -> None:
    entry = localengine.catalog_entry("gemma-3-4b")
    assert entry is not None
    model_url = hf(entry["repo"], entry["file"])
    mmproj_url = hf(entry["repo"], entry["mmproj"])
    web.files[model_url] = os.urandom(2 * CHUNK)
    web.files[mmproj_url] = os.urandom(CHUNK)
    download = localengine.start_download(catalog_id="gemma-3-4b")
    ids = [d["id"] for d in localengine.downloads()]
    assert len(ids) == 2 and ids[0] == download["id"]
    companion = localengine.downloads()[1]
    assert companion["file"] == "mmproj-model-f16.gguf"
    assert companion["model_id"] == "gemma-3-4b-it-Q4_K_M"
    assert companion["target"] == str(localengine.models_dir() / "gemma-3-4b-it-Q4_K_M.mmproj.gguf")
    await wait_until(lambda: all(finished(i) for i in ids), what="both downloads")
    assert all(download_status(i) == "done" for i in ids)

    models = localengine.list_models()
    assert [m["id"] for m in models] == ["gemma-3-4b-it-Q4_K_M"]  # the companion is not a model
    assert models[0]["vision"] is True
    assert localengine.has_mmproj("gemma-3-4b-it-Q4_K_M")
    assert catalog.is_vision_model("local", "gemma-3-4b-it-Q4_K_M") is True
    infos = localengine.model_infos()
    assert infos[0]["vision"] is True and "vision" in infos[0]["tags"]


# --------------------------------------------------------------------------- #
# Models on disk
# --------------------------------------------------------------------------- #


def test_list_models_ids_labels_fit_and_vision(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(localengine, "hardware", lambda: {"ram_gb": 16.0})
    make_model("tiny", 4096)
    make_model("Qwen2.5-7B-Instruct-Q4_K_M", 8192)
    (localengine.models_dir() / "tiny.mmproj.gguf").write_bytes(b"proj")
    (localengine.models_dir() / "half.gguf.part").write_bytes(b"partial")
    (localengine.models_dir() / "notes.txt").write_text("ignored")

    models = localengine.list_models()
    assert [m["id"] for m in models] == ["Qwen2.5-7B-Instruct-Q4_K_M", "tiny"]
    tiny = models[1]
    assert tiny["file"] == "tiny.gguf"
    assert tiny["path"] == str(localengine.models_dir() / "tiny.gguf")
    assert tiny["size_bytes"] == 4096
    assert tiny["size_label"] == "4 KB"
    assert tiny["fit"] == "fits"
    assert tiny["loaded"] is False
    assert tiny["vision"] is True
    assert tiny["catalog_id"] is None and tiny["name"] == "tiny"
    assert tiny["modified_at"]
    qwen = models[0]
    assert qwen["catalog_id"] == "qwen2.5-7b"
    assert qwen["name"] == "Qwen2.5 7B Instruct"
    assert qwen["family"] == "qwen" and qwen["params"] == "7B" and qwen["quant"] == "Q4_K_M"
    assert qwen["vision"] is False
    assert catalog.is_vision_model("local", "tiny") is True
    assert catalog.is_vision_model("local", "Qwen2.5-7B-Instruct-Q4_K_M") is False
    # A vision-looking name alone never counts (§30.1).
    make_model("llava-vision-Q4_K_M")
    assert catalog.is_vision_model("local", "llava-vision-Q4_K_M") is False
    assert localengine.get_model("tiny")["id"] == "tiny"
    assert localengine.get_model("nope") is None
    assert localengine.has_model("../tiny") is False

    infos = localengine.model_infos()
    by_id = {info["id"]: info for info in infos}
    assert by_id["Qwen2.5-7B-Instruct-Q4_K_M"]["tags"] == ["local", "8 KB", "tools"]
    assert by_id["tiny"]["tags"] == ["local", "4 KB", "vision"]
    assert by_id["tiny"]["context_length"] == config.get_settings().local_context
    assert by_id["tiny"]["input_price_per_m"] == 0.0 and by_id["tiny"]["output_price_per_m"] == 0.0
    assert by_id["tiny"]["provider"] == "local"


async def test_import_model_link_copy_and_move(engine: int, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    source = elsewhere / "Imported-Q4_K_M.gguf"
    source.write_bytes(b"GGUF" + b"\1" * 100)
    (elsewhere / "Imported-Q4_K_M.mmproj.gguf").write_bytes(b"proj")

    linked = await localengine.import_model(str(source))
    assert linked["id"] == "Imported-Q4_K_M"
    target = localengine.models_dir() / "Imported-Q4_K_M.gguf"
    assert target.is_symlink() and target.resolve() == source.resolve()
    assert (localengine.models_dir() / "Imported-Q4_K_M.mmproj.gguf").is_symlink()
    assert linked["vision"] is True
    assert linked["size_bytes"] == 104
    with pytest.raises(localengine.LocalError) as duplicate:
        await localengine.import_model(str(source))
    assert duplicate.value.status == 409

    copied_source = elsewhere / "Copied-Q4_K_M.gguf"
    copied_source.write_bytes(b"GGUF" + b"\2" * 50)
    copied = await localengine.import_model(str(copied_source), mode="copy")
    copied_target = Path(copied["path"])
    assert copied_target.is_file() and not copied_target.is_symlink()
    assert copied_source.is_file()  # copy keeps the original

    moved_source = elsewhere / "Moved-Q4_K_M.gguf"
    moved_source.write_bytes(b"GGUF" + b"\3" * 50)
    moved = await localengine.import_model(str(moved_source), mode="move")
    assert Path(moved["path"]).is_file() and not moved_source.exists()

    for bad in (str(tmp_path / "missing.gguf"), str(elsewhere), ""):
        with pytest.raises(localengine.LocalError) as invalid:
            await localengine.import_model(bad)
        assert invalid.value.status == 400
    with pytest.raises(localengine.LocalError):
        await localengine.import_model(str(source), mode="teleport")
    assert {m["id"] for m in localengine.list_models()} == {"Imported-Q4_K_M", "Copied-Q4_K_M", "Moved-Q4_K_M"}


async def test_delete_model_refuses_while_loaded_unless_forced(engine: int) -> None:
    make_model("tiny")
    (localengine.models_dir() / "tiny.mmproj.gguf").write_bytes(b"proj")
    (localengine.models_dir() / "tiny.gguf.part").write_bytes(b"leftover")
    with pytest.raises(localengine.LocalError) as unknown:
        await localengine.delete_model("nope")
    assert unknown.value.status == 404

    make_model("other")
    await localengine.ensure_model("tiny")
    await localengine.ensure_model("other")
    localengine.set_pinned("tiny", True)
    try:
        assert {m["id"]: m["loaded"] for m in localengine.list_models()} == {"other": True, "tiny": True}
        with pytest.raises(localengine.LocalError) as loaded:
            await localengine.delete_model("tiny")
        assert loaded.value.status == 409
        assert localengine.model_path("tiny").exists()

        # force stops just that model's instance; its pin goes with it.
        outcome = await localengine.delete_model("tiny", force=True)
        assert outcome == {"ok": True, "id": "tiny", "removed": ["tiny.gguf", "tiny.mmproj.gguf", "tiny.gguf.part"]}
        assert localengine.server_state("tiny")["status"] == "stopped"
        assert running_models() == ["other"]
        assert localengine.pinned_models() == []
        assert sorted(p.name for p in localengine.models_dir().iterdir()) == ["other.gguf"]
        assert [m["id"] for m in localengine.list_models()] == ["other"]
    finally:
        await localengine.stop_server()


# --------------------------------------------------------------------------- #
# Server lifecycle
# --------------------------------------------------------------------------- #


async def test_ensure_model_starts_the_fake_server_and_the_provider_chats(engine: int) -> None:
    make_model("tiny")
    provider = registry.get_provider("local")
    assert isinstance(provider, LocalProvider)
    assert provider.name == "local" and provider.label == "Built-in (llama.cpp)"
    assert provider.configured() is True
    assert provider.base_url() == f"http://127.0.0.1:{engine}/v1"
    assert provider.requires_key is False and provider.retry_without_tools is True
    assert registry.account_ids("local") == ["default"]
    assert isinstance(registry.get_provider("local", "work"), LocalProvider)

    try:
        base_url = await localengine.ensure_model("tiny")
        assert base_url == f"http://127.0.0.1:{engine}"
        state = localengine.server_state("tiny")
        assert state["status"] == "running"
        assert state["model"] == "tiny"
        assert state["port"] == engine
        assert state["pid"] and alive(state["pid"])
        assert state["base_url"] == base_url
        assert state["started_at"] and state["last_used_at"]
        assert state["restart_needed"] is False
        assert state["error"] is None
        assert state["idle_stop_minutes"] == 30
        assert state["active_requests"] == 0 and state["pinned"] is False
        assert state["memory_bytes"] == localengine.memory_estimate("tiny")
        assert set(state) == set(localengine.SERVER_KEYS)
        assert any("listening" in line for line in localengine.server_log())
        assert localengine.list_models()[0]["loaded"] is True
        assert "loaded" in localengine.model_infos()[0]["tags"]
        assert localengine.servers() == [state]
        assert localengine.server_state() == state  # the summary is the one running instance

        # Already running with that model: nothing changes.
        assert await localengine.ensure_model("tiny") == base_url
        assert localengine.server_state("tiny")["pid"] == state["pid"]

        reply = await provider.chat("tiny", "You are terse.", [{"role": "user", "content": "hello there"}], [])
        assert reply.text == "echo: hello there"
        assert reply.usage["input_tokens"] == 12 and reply.usage["output_tokens"] == 5
        assert reply.tool_calls == []

        tool = {"name": "ping", "description": "Ping", "parameters": {"type": "object", "properties": {}}}
        reply = await provider.chat("tiny", "sys", [{"role": "user", "content": "please call tool ping"}], [tool])
        assert [call.name for call in reply.tool_calls] == ["ping"]
        assert reply.tool_calls[0].arguments == {"echo": "please call tool ping"}
        assert reply.text == ""
        assert localengine.server_state("tiny")["last_used_at"] >= state["last_used_at"]
        assert localengine.server_state("tiny")["active_requests"] == 0  # begin/end balanced

        # The connectivity test reuses the models/test reply shape.
        verdict = await localengine.test_model("tiny")
        assert verdict["ok"] is True
        assert verdict["model"] == "local:tiny"
        assert verdict["reply"] == "echo: ping"
        assert isinstance(verdict["latency_ms"], int)
        assert verdict["account"] == "default"
    finally:
        stopped = await localengine.stop_server()
    assert stopped == ["tiny"]
    summary = localengine.server_state()
    assert summary["status"] == "stopped" and summary["pid"] is None and summary["model"] is None
    assert summary["port"] == engine
    assert localengine.servers() == [] and localengine.pool_state()["running"] == []
    await asyncio.sleep(0.05)
    assert not alive(state["pid"])
    assert localengine.list_models()[0]["loaded"] is False
    assert await localengine.stop_server() == []  # idempotent


async def test_two_models_run_side_by_side_on_their_own_ports(engine: int) -> None:
    """§31: a second model no longer stops the first — each gets its own port and process."""
    make_model("tiny")
    make_model("tiny2")
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        first_url = await localengine.ensure_model("tiny")
        second_url = await localengine.ensure_model("tiny2")
        first = localengine.server_state("tiny")
        second = localengine.server_state("tiny2")
        assert first["status"] == "running" and second["status"] == "running"
        assert first["port"] == engine and second["port"] > engine
        assert first_url != second_url and second_url == f"http://127.0.0.1:{second['port']}"
        assert first["pid"] != second["pid"]
        assert alive(first["pid"]) and alive(second["pid"])
        assert {m["id"]: m["loaded"] for m in localengine.list_models()} == {"tiny": True, "tiny2": True}
        assert [s["model"] for s in localengine.servers()] == ["tiny", "tiny2"]  # by started_at
        assert localengine.pool_state()["running"] == ["tiny", "tiny2"]
        assert localengine.pool_state()["usage_bytes"] == first["memory_bytes"] + second["memory_bytes"]
        assert instance("tiny").argv[instance("tiny").argv.index("--port") + 1] == str(engine)
        assert instance("tiny2").argv[instance("tiny2").argv.index("--port") + 1] == str(second["port"])

        # Both answer at the same time, each through its own URL.
        provider = registry.get_provider("local")
        replies = await asyncio.gather(
            provider.chat("tiny", "sys", [{"role": "user", "content": "one"}], []),
            provider.chat("tiny2", "sys", [{"role": "user", "content": "two"}], []),
        )
        assert [reply.text for reply in replies] == ["echo: one", "echo: two"]
        assert localengine.server_state("tiny")["active_requests"] == 0
        assert localengine.server_state("tiny2")["active_requests"] == 0

        # start_server on a loaded model returns it as is (no restart).
        third = await localengine.start_server("tiny2")
        assert third["pid"] == second["pid"] and third["model"] == "tiny2"

        # Stopping one leaves the other serving.
        assert await localengine.stop_server("tiny") == ["tiny"]
        assert running_models() == ["tiny2"]
        await asyncio.sleep(0.05)
        assert not alive(first["pid"]) and alive(second["pid"])
        assert {m["id"]: m["loaded"] for m in localengine.list_models()} == {"tiny": False, "tiny2": True}
        assert await localengine.stop_server("tiny") == []  # not running: nothing to stop

        events = drain(queue)
        started = [e for e in events if e["type"] == "local_server" and e["status"] == "running"]
        assert {(e["model"], e["port"]) for e in started} == {("tiny", engine), ("tiny2", second["port"])}
        stopped = [e for e in events if e["type"] == "local_server" and e["status"] == "stopped"]
        assert [(e["model"], e["port"]) for e in stopped] == [("tiny", engine)]
        pools = [e for e in events if e["type"] == "local_pool"]
        assert pools and pools[-1]["running"] == ["tiny2"]
        assert any(e["running"] == ["tiny", "tiny2"] for e in pools)
        assert set(pools[-1]) >= {"budget_bytes", "usage_bytes", "running", "pinned", "max_servers", "ram_gb"}
        lines = [e for e in events if e["type"] == "local_server" and e.get("line")]
        assert lines and all(e["status"] == "starting" and e["model"] and e["port"] for e in lines)
    finally:
        bus.unsubscribe(queue)
        await localengine.stop_server()
    assert localengine.servers() == []


async def test_idle_stop_with_a_patched_clock(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Idle stop is per instance: the stale one goes, a recently used, a pinned or a busy one stays."""
    make_model("tiny")
    make_model("pinned")
    make_model("busy")
    try:
        await localengine.ensure_model("tiny")
        assert await localengine.check_idle() is False  # just used

        config.update_settings({"local_idle_stop_minutes": 0})
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 3 * 3600)
        assert await localengine.check_idle() is False  # 0 = never
        assert localengine.server_state("tiny")["status"] == "running"

        config.update_settings({"local_idle_stop_minutes": 30})
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 29 * 60)
        assert await localengine.check_idle() is False
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 31 * 60)
        assert await localengine.check_idle() is True
        assert localengine.server_state("tiny")["status"] == "stopped"
        assert localengine.server_state()["status"] == "stopped"

        # Three instances, one stale: only that one stops. Pinned and busy ones never do.
        monkeypatch.setattr(localengine, "_monotonic", time.monotonic)
        await localengine.start_server("pinned", pin=True)
        await localengine.ensure_model("busy")
        await localengine.ensure_model("tiny")
        localengine.begin_request("busy")
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 31 * 60)
        assert await localengine.check_idle() is True
        assert running_models() == ["pinned", "busy"]
        localengine.end_request("busy")  # touched: not stale any more
        assert await localengine.check_idle() is False
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 62 * 60)
        assert await localengine.check_idle() is True
        assert running_models() == ["pinned"]

        # The loop itself: patched interval, the same verdict.
        monkeypatch.setattr(localengine, "_monotonic", time.monotonic)
        await localengine.ensure_model("tiny")
        monkeypatch.setattr(localengine, "IDLE_CHECK_SECONDS", 0.05)
        monkeypatch.setattr(localengine, "_monotonic", lambda: time.monotonic() + 31 * 60)
        loop_task = asyncio.create_task(localengine.idle_loop())
        try:
            await wait_until(lambda: localengine.server_state("tiny")["status"] == "stopped", timeout=5, what="idle stop")
        finally:
            loop_task.cancel()
            await asyncio.wait([loop_task])
        assert running_models() == ["pinned"]
    finally:
        await localengine.stop_server()


async def test_restart_needed_after_a_settings_change(engine: int) -> None:
    """``restart_needed`` is per instance; the next ``ensure_model`` restarts only that model."""
    make_model("tiny")
    make_model("other")
    try:
        await localengine.ensure_model("tiny")
        await localengine.ensure_model("other")
        first = localengine.server_state("tiny")
        other = localengine.server_state("other")
        assert first["restart_needed"] is False and other["restart_needed"] is False
        config.update_settings({"local_context": 4096})
        assert localengine.server_state("tiny")["restart_needed"] is True
        assert localengine.server_state("other")["restart_needed"] is True
        assert localengine.server_state()["restart_needed"] is True  # the summary follows its instance
        assert all(s["restart_needed"] for s in localengine.servers())
        assert await localengine.ensure_model("tiny") == first["base_url"]  # the same port again
        second = localengine.server_state("tiny")
        assert second["pid"] != first["pid"]
        assert second["restart_needed"] is False
        assert "4096" in instance("tiny").argv  # `-c context * parallel`
        # The other instance was left alone: still the old process, still marked.
        assert localengine.server_state("other")["pid"] == other["pid"]
        assert localengine.server_state("other")["restart_needed"] is True
        assert alive(other["pid"])

        config.update_settings({"local_parallel": 2, "local_threads": 4, "local_extra_args": "--flash-attn on"})
        assert localengine.server_state("tiny")["restart_needed"] is True
        await localengine.ensure_model("tiny")
        third = localengine.server_state("tiny")
        assert third["pid"] != second["pid"]
        argv = instance("tiny").argv
        assert argv[argv.index("-c") + 1] == "8192"
        assert argv[argv.index("-np") + 1] == "2"
        assert argv[argv.index("-t") + 1] == "4"
        assert argv[-2:] == ["--flash-attn", "on"]
        assert "--jinja" in argv and "--mmproj" not in argv
        assert argv[argv.index("--port") + 1] == str(engine)

        # A busy instance is not restarted under its request; the flag stays for the next idle use.
        config.update_settings({"local_context": 2048})
        localengine.begin_request("tiny")
        await localengine.ensure_model("tiny")
        assert localengine.server_state("tiny")["pid"] == third["pid"]
        assert localengine.server_state("tiny")["restart_needed"] is True
        localengine.end_request("tiny")
        await localengine.ensure_model("tiny")
        assert localengine.server_state("tiny")["pid"] != third["pid"]
        assert localengine.server_state("tiny")["restart_needed"] is False
    finally:
        await localengine.stop_server()


def test_argv_carries_the_projector_and_the_settings(engine: int) -> None:
    make_model("tiny")
    (localengine.models_dir() / "tiny.mmproj.gguf").write_bytes(b"proj")
    config.update_settings({"local_gpu_layers": 12, "local_threads": 0})
    binary = localengine.find_binary()
    assert binary is not None and binary.source == "setting"
    argv = localengine._argv_for("tiny", binary)  # noqa: SLF001
    assert argv[:2] == [sys.executable, str(SCRIPT)]
    assert argv[argv.index("-m") + 1] == str(localengine.model_path("tiny"))
    assert argv[argv.index("-ngl") + 1] == "12"
    assert argv[argv.index("--mmproj") + 1] == str(localengine.mmproj_path("tiny"))
    assert "-t" not in argv
    assert argv[argv.index("--host") + 1] == "127.0.0.1"


async def test_a_foreign_port_is_skipped_and_no_free_port_is_a_readable_error(
    engine: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§31.1: the pool never takes a port a foreign process holds — it moves up; none free = error."""
    make_model("tiny")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", engine))
    blocker.listen(1)
    try:
        state = await localengine.start_server("tiny")
        assert state["status"] == "running" and state["port"] > engine
        assert state["base_url"] == f"http://127.0.0.1:{state['port']}"
        assert localengine.server_state()["port"] == state["port"]
        assert await localengine.stop_server() == ["tiny"]

        # With a single port to try, the v3.8 refusal comes back.
        monkeypatch.setattr(localengine, "PORT_RANGE", 1)
        with pytest.raises(localengine.LocalError) as error:
            await localengine.start_server("tiny")
        assert str(error.value) == f"Port {engine} is in use — change it under Advanced"
        assert error.value.status == 409
        state = localengine.server_state()
        assert state["status"] == "error" and state["error"] == str(error.value)
        assert state["pid"] is None and state["model"] == "tiny"
        assert localengine.servers()[0]["status"] == "error"
        assert localengine.pool_state()["running"] == []
        # …and the same text reaches an agent through the provider.
        with pytest.raises(ProviderError, match="is in use"):
            await LocalProvider().chat("tiny", "sys", [{"role": "user", "content": "hi"}], [])
        # A stop clears the error row without counting it as stopped.
        assert await localengine.stop_server("tiny") == []
        assert localengine.servers() == []
        assert localengine.server_state()["status"] == "stopped"
    finally:
        blocker.close()
    try:
        # The port freed, the same single-port pool starts on it.
        assert (await localengine.start_server("tiny"))["port"] == engine
    finally:
        await localengine.stop_server()


async def test_auto_start_off_refuses_and_a_running_server_is_still_used(engine: int) -> None:
    make_model("tiny")
    config.update_settings({"local_auto_start": False})
    with pytest.raises(localengine.LocalError) as refused:
        await localengine.ensure_model("tiny")
    assert refused.value.status == 409
    assert "start it from Settings" in str(refused.value)
    with pytest.raises(ProviderError, match="start it from Settings"):
        await LocalProvider().chat("tiny", "sys", [{"role": "user", "content": "hi"}], [])
    assert localengine.server_state()["status"] == "stopped"

    # Started by hand it is used; asking for another model is refused again.
    make_model("tiny2")
    try:
        started = await localengine.start_server("tiny")
        assert started["status"] == "running" and started["model"] == "tiny"
        assert await localengine.ensure_model("tiny") == started["base_url"]
        with pytest.raises(localengine.LocalError, match="start it from Settings"):
            await localengine.ensure_model("tiny2")
        assert running_models() == ["tiny"]
        assert localengine.server_state()["model"] == "tiny"
        # A settings change is not restarted behind the user's back either: the running
        # instance keeps serving (marked), and an explicit start restarts it.
        config.update_settings({"local_context": 4096})
        assert await localengine.ensure_model("tiny") == started["base_url"]
        assert localengine.server_state("tiny")["pid"] == started["pid"]
        assert localengine.server_state("tiny")["restart_needed"] is True
        restarted = await localengine.start_server("tiny")
        assert restarted["pid"] != started["pid"] and restarted["restart_needed"] is False
    finally:
        await localengine.stop_server()


async def test_unknown_model_missing_engine_and_a_crashing_binary(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(localengine.LocalError) as unknown:
        await localengine.ensure_model("nope")
    assert unknown.value.status == 404
    assert str(unknown.value) == "No local model 'nope' — download it in Settings → Models → Built-in"
    with pytest.raises(ProviderError, match="No local model 'nope'"):
        await LocalProvider().chat("nope", "sys", [{"role": "user", "content": "hi"}], [])
    with pytest.raises(localengine.LocalError) as bad_start:
        await localengine.start_server("nope")
    assert bad_start.value.status == 400

    make_model("tiny")
    config.update_settings({"local_server_binary": ""})
    monkeypatch.setattr(localengine.shutil, "which", lambda name: None)
    assert LocalProvider().configured() is False
    with pytest.raises(localengine.LocalError) as no_engine:
        await localengine.start_server("tiny")
    assert no_engine.value.status == 409
    assert "not installed" in str(no_engine.value)
    with pytest.raises(ProviderError, match="not installed"):
        await LocalProvider().chat("tiny", "sys", [{"role": "user", "content": "hi"}], [])

    # A binary that exits at once: the error carries its last output.
    monkeypatch.undo()
    config.update_settings(
        {"local_server_binary": f"{sys.executable} -c \"import sys; print('boom: no such model', file=sys.stderr); sys.exit(3)\""}
    )
    assert localengine.engine_status()["installed"] is True
    with pytest.raises(localengine.LocalError) as crashed:
        await localengine.start_server("tiny")
    assert crashed.value.status == 502
    assert "exited with code 3" in str(crashed.value)
    assert "boom: no such model" in str(crashed.value)
    state = localengine.server_state()
    assert state["status"] == "error" and state["pid"] is None and "boom" in state["error"]
    assert state["model"] == "tiny" and state["base_url"] is None
    assert localengine.server_state("tiny") == state
    assert "boom: no such model" in localengine.server_log()
    assert "boom: no such model" in localengine.server_log("tiny")
    assert localengine.server_log("nope") == []
    assert localengine.list_models()[0]["loaded"] is False  # an error row is not loaded
    assert localengine.pool_state()["running"] == [] and localengine.pool_state()["usage_bytes"] == 0
    with pytest.raises(ProviderError, match="exited with code 3"):
        await LocalProvider().chat("tiny", "sys", [{"role": "user", "content": "hi"}], [])


async def test_start_timeout_reports_the_log_tail(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    make_model("tiny")
    monkeypatch.setattr(localengine, "START_TIMEOUT", 0.05)
    monkeypatch.setattr(localengine, "HEALTH_INTERVAL", 0.02)
    with pytest.raises(localengine.LocalError) as slow:
        await localengine.start_server("tiny")
    assert "did not answer /health" in str(slow.value)
    state = localengine.server_state()
    assert state["status"] == "error" and state["pid"] is None
    # The process group was killed, not left behind.
    await asyncio.sleep(0.1)
    assert instance("tiny").proc is None and not instance("tiny").alive()


async def test_shutdown_stops_the_server_and_cancels_downloads(engine: int, web: FakeWeb) -> None:
    make_model("tiny")
    web.delay = 0.05
    url = hf("someone/Slow-GGUF", "Slow-Q4_K_M.gguf")
    web.files[url] = os.urandom(50 * CHUNK)
    make_model("tiny2")
    download = localengine.start_download(url=url)
    await localengine.ensure_model("tiny")
    await localengine.ensure_model("tiny2")
    pids = [s["pid"] for s in localengine.servers()]
    assert len(pids) == 2
    await localengine.shutdown()
    assert localengine.server_state()["status"] == "stopped"
    assert localengine.servers() == []
    await asyncio.sleep(0.05)
    assert not any(alive(pid) for pid in pids)
    assert download_status(download["id"]) == "cancelled"
    assert (localengine.models_dir() / "Slow-Q4_K_M.gguf.part").exists()


# --------------------------------------------------------------------------- #
# The pool (§31): memory, admission, eviction, pins
# --------------------------------------------------------------------------- #


def test_memory_estimate_budget_and_max_servers(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    make_model("tiny", 4096)
    make_model("seeing", 8192)
    (localengine.models_dir() / "seeing.mmproj.gguf").write_bytes(b"\0" * 1000)
    config.update_settings({"local_context": 2048, "local_parallel": 2})
    kv_tiny = localengine.kv_cache_bytes(4096, 2048, 2)
    kv_seeing = localengine.kv_cache_bytes(8192 + 1000, 2048, 2)
    # A tiny file is floored at 0.5 B parameters: 2048 × 2 × 16 KiB × 0.5.
    assert kv_tiny == kv_seeing == int(2048 * 2 * 16 * 1024 * 0.5)
    # A real 4.7 GB Q4 file (~7.8 B) reserves about 1 GB at 8192 tokens.
    assert 0.9 * 1024**3 < localengine.kv_cache_bytes(4_700_000_000, 8192, 1) < 1.1 * 1024**3
    assert localengine.memory_estimate("tiny") == int(4096 * 1.1 + kv_tiny + localengine.MODEL_OVERHEAD_BYTES)
    assert localengine.memory_estimate("seeing") == int((8192 + 1000) * 1.1 + kv_seeing + localengine.MODEL_OVERHEAD_BYTES)
    assert localengine.memory_estimate("nope") == int(localengine.kv_cache_bytes(0, 2048, 2) + localengine.MODEL_OVERHEAD_BYTES)
    by_id = {m["id"]: m for m in localengine.list_models()}
    assert by_id["tiny"]["memory_estimate_bytes"] == localengine.memory_estimate("tiny")
    assert by_id["seeing"]["memory_estimate_bytes"] == localengine.memory_estimate("seeing")

    gib = 1024**3
    assert localengine.memory_budget_bytes() == 64 * gib  # the fixture's explicit budget
    config.update_settings({"local_memory_budget_gb": 2.5})
    assert localengine.memory_budget_bytes() == int(2.5 * gib)
    config.update_settings({"local_memory_budget_gb": 0})
    monkeypatch.setattr(localengine, "hardware", lambda: {"ram_gb": 16.0})
    assert localengine.memory_budget_bytes() == int(16 * 0.7 * gib)
    monkeypatch.setattr(localengine, "hardware", lambda: {"ram_gb": None})
    assert localengine.memory_budget_bytes() == 8 * gib

    assert localengine.max_servers() == 8
    config.update_settings({"local_max_servers": 3})
    assert localengine.max_servers() == 3
    pool = localengine.pool_state()
    assert pool["budget_bytes"] == 8 * gib and pool["budget_gb"] == 8.0
    assert pool["usage_bytes"] == 0 and pool["usage_gb"] == 0.0 and pool["max_servers"] == 3
    assert pool["running"] == [] and pool["pinned"] == [] and pool["ram_gb"] is None
    assert localengine.pool_usage() == 0


async def test_a_model_bigger_than_the_whole_budget_is_refused(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    make_model("huge")
    monkeypatch.setattr(localengine, "memory_estimate", lambda model_id: 6 * 1024**3)
    config.update_settings({"local_memory_budget_gb": 4})
    with pytest.raises(localengine.LocalError) as refused:
        await localengine.ensure_model("huge")
    assert refused.value.status == 409
    assert "too big" in str(refused.value) and "6.4 GB" in str(refused.value) and "4.3 GB" in str(refused.value)
    with pytest.raises(localengine.LocalError, match="too big"):
        await localengine.start_server("huge")
    with pytest.raises(ProviderError, match="too big"):
        await LocalProvider().chat("huge", "sys", [{"role": "user", "content": "hi"}], [])
    assert localengine.servers() == []  # nothing was even attempted
    config.update_settings({"local_memory_budget_gb": 7})
    try:
        assert (await localengine.start_server("huge"))["memory_bytes"] == 6 * 1024**3
        assert localengine.pool_state()["usage_bytes"] == 6 * 1024**3
    finally:
        await localengine.stop_server()


async def test_admission_evicts_the_least_recently_used_idle_instance(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The budget fits exactly one instance: loading another unloads the idle one (LRU first)."""
    for name in ("a", "b", "c"):
        make_model(name)
    gib = 1024**3
    monkeypatch.setattr(localengine, "memory_estimate", lambda model_id: gib)
    config.update_settings({"local_memory_budget_gb": 1.5})
    bus.bind_loop(asyncio.get_running_loop())
    queue = bus.subscribe()
    try:
        await localengine.ensure_model("a")
        first = localengine.server_state("a")
        assert localengine.pool_state()["usage_bytes"] == gib
        await localengine.ensure_model("b")
        assert running_models() == ["b"]
        assert localengine.server_state("a")["status"] == "stopped"
        await asyncio.sleep(0.05)
        assert not alive(first["pid"])
        assert localengine.server_state("b")["port"] == engine  # the freed first port is reused
        events = drain(queue)
        stopped = [e for e in events if e["type"] == "local_server" and e["status"] == "stopped"]
        assert [e["model"] for e in stopped] == ["a"]

        # Room for two: the *least recently used* goes, not the oldest.
        config.update_settings({"local_memory_budget_gb": 2.5})
        await localengine.ensure_model("a")
        assert running_models() == ["b", "a"]
        localengine.touch("b")  # b is now the most recently used, a the LRU
        await localengine.ensure_model("c")
        assert running_models() == ["b", "c"]
        # A running model is reused, never evicted for itself.
        assert await localengine.ensure_model("b") == localengine.server_state("b")["base_url"]
        assert running_models() == ["b", "c"]
    finally:
        bus.unsubscribe(queue)
        await localengine.stop_server()


async def test_a_busy_instance_is_never_evicted(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """With only busy instances in the way the request waits, then fails with a 503."""
    make_model("a")
    make_model("b")
    monkeypatch.setattr(localengine, "memory_estimate", lambda model_id: 1024**3)
    monkeypatch.setattr(localengine, "ADMISSION_INTERVAL", 0.05)
    config.update_settings({"local_memory_budget_gb": 1.5, "local_admission_timeout": 1})
    try:
        await localengine.ensure_model("a")
        localengine.begin_request("a")
        assert localengine.server_state("a")["active_requests"] == 1
        started = time.monotonic()
        with pytest.raises(localengine.LocalError) as busy:
            await localengine.ensure_model("b")
        assert busy.value.status == 503
        assert str(busy.value) == (
            "All loaded models are busy and b does not fit next to them — raise the memory budget, "
            "unpin a model, or wait"
        )
        assert 0.9 <= time.monotonic() - started < 5
        assert running_models() == ["a"]  # a survived
        with pytest.raises(ProviderError, match="are busy"):
            await LocalProvider().chat("b", "sys", [{"role": "user", "content": "hi"}], [])

        # A waiter gets in as soon as the request finishes.
        waiter = asyncio.create_task(localengine.ensure_model("b"))
        await asyncio.sleep(0.2)
        assert not waiter.done()
        localengine.end_request("a")
        assert localengine.server_state("a")["active_requests"] == 0
        await asyncio.wait_for(waiter, timeout=10)
        assert running_models() == ["b"]
        # begin/end on an unknown model are harmless.
        localengine.begin_request("nope")
        localengine.end_request("nope")
        localengine.end_request("b")
        assert localengine.server_state("b")["active_requests"] == 0  # never below zero
    finally:
        await localengine.stop_server()


async def test_pinned_models_survive_eviction_and_come_back_after_a_restart(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    make_model("keep")
    make_model("other")
    monkeypatch.setattr(localengine, "memory_estimate", lambda model_id: 1024**3)
    config.update_settings({"local_memory_budget_gb": 1.5})
    pins_file = config.data_dir() / "local_pins.json"

    # Pinning a cold model just records it.
    assert localengine.set_pinned("keep", True) == {"model": "keep", "pinned": True, "running": False}
    assert json.loads(pins_file.read_text()) == {"pinned": ["keep"]}
    assert localengine.pinned_models() == ["keep"]
    assert localengine.list_models()[0]["pinned"] is True
    assert localengine.server_state("keep")["pinned"] is True
    with pytest.raises(localengine.LocalError) as unknown:
        localengine.set_pinned("nope", True)
    assert unknown.value.status == 404

    await localengine.ensure_model("keep")
    assert localengine.server_state("keep")["pinned"] is True
    assert localengine.pool_state()["pinned"] == ["keep"]
    # A pinned, idle instance is never evicted: the refusal comes back at once.
    with pytest.raises(localengine.LocalError) as blocked:
        await localengine.ensure_model("other")
    assert blocked.value.status == 503 and "unpin a model" in str(blocked.value)
    assert running_models() == ["keep"]

    # Room for two: an idle one beside the pinned one is evicted for a third… but not
    # when the pinned one alone leaves no room — nothing is unloaded for nothing.
    make_model("spare")
    config.update_settings({"local_memory_budget_gb": 2.5})
    await localengine.ensure_model("spare")
    assert running_models() == ["keep", "spare"]
    await localengine.ensure_model("other")
    assert running_models() == ["keep", "other"]
    config.update_settings({"local_memory_budget_gb": 1.9})
    with pytest.raises(localengine.LocalError, match="unpin a model"):
        await localengine.ensure_model("spare")
    assert running_models() == ["keep", "other"]  # `other` was not evicted in vain
    await localengine.stop_server("other")
    config.update_settings({"local_memory_budget_gb": 1.5})

    # Unpinned it goes like any other; pinning through start_server works too.
    unpinned = localengine.set_pinned("keep", False)
    assert unpinned["status"] == "running" and unpinned["pinned"] is False
    assert localengine.pinned_models() == []
    await localengine.ensure_model("other")
    assert running_models() == ["other"]
    state = await localengine.start_server("keep", pin=True)
    assert state["pinned"] is True and running_models() == ["keep"]
    assert json.loads(pins_file.read_text()) == {"pinned": ["keep"]}
    # start_server without `pin` leaves the flag alone.
    assert (await localengine.start_server("keep"))["pinned"] is True
    pid = state["pid"]

    # A restart: reset() forgets the memory (the fixture does the same between tests),
    # start_pinned() — what app.lifespan kicks off — warms the pinned model up again.
    localengine.reset()
    await asyncio.sleep(0.05)
    assert not alive(pid)
    assert localengine.servers() == []
    assert localengine.pinned_models() == ["keep"]  # read back from disk
    try:
        assert await localengine.start_pinned() == ["keep"]
        state = localengine.server_state("keep")
        assert state["status"] == "running" and state["pinned"] is True and state["pid"] != pid
        assert await localengine.start_pinned() == ["keep"]  # already running: returned, not restarted
        assert localengine.server_state("keep")["pid"] == state["pid"]

        # Best effort: a vanished file is skipped, a missing engine starts nothing, nothing raises.
        localengine.set_pinned("other", True)
        (localengine.models_dir() / "other.gguf").unlink()
        assert await localengine.start_pinned() == ["keep"]
        config.update_settings({"local_server_binary": "/nowhere/llama-server"})
        assert await localengine.start_pinned() == []
    finally:
        config.update_settings({"local_server_binary": f"{sys.executable} {SCRIPT}"})
        await localengine.stop_server()


def test_start_pinned_runs_from_the_app_lifespan(engine: int, data_dir: Path) -> None:
    from agentdesk.app import create_app

    make_model("warm")
    localengine.set_pinned("warm", True)
    localengine.reset()
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        wait_until_sync(
            lambda: any(s["status"] == "running" for s in client.get("/api/local/servers").json()),
            what="the pinned model to start",
        )
        state = client.get("/api/local/servers").json()[0]
        assert state["model"] == "warm" and state["pinned"] is True and alive(state["pid"])
        assert client.get("/api/local/pool").json()["pinned"] == ["warm"]
    time.sleep(0.1)
    assert not alive(state["pid"])


async def test_a_cancelled_start_leaves_nothing_behind(engine: int) -> None:
    """An agent turn cancelled while its model loads: the half-started process is killed."""
    make_model("tiny")
    make_model("other")
    try:
        starter = asyncio.create_task(localengine.ensure_model("tiny"))
        await wait_until(lambda: localengine.server_state("tiny")["status"] == "starting", what="the start")
        pid = localengine.server_state("tiny")["pid"]
        assert pid and alive(pid)
        starter.cancel()
        await asyncio.wait([starter])
        assert starter.cancelled()
        assert localengine.servers() == [] and localengine.pool_state()["usage_bytes"] == 0
        await asyncio.sleep(0.05)
        assert not alive(pid)
        # The lock was released and the port freed: the pool works as before.
        assert await localengine.ensure_model("tiny") == f"http://127.0.0.1:{engine}"
        await localengine.ensure_model("other")
        assert running_models() == ["tiny", "other"]
    finally:
        await localengine.stop_server()


async def test_max_servers_caps_the_pool(engine: int) -> None:
    for name in ("a", "b", "c"):
        make_model(name)
    config.update_settings({"local_max_servers": 2})
    try:
        await localengine.ensure_model("a")
        await localengine.ensure_model("b")
        assert running_models() == ["a", "b"]
        await localengine.ensure_model("c")  # the LRU (a) makes way
        assert running_models() == ["b", "c"]
        assert localengine.pool_state()["max_servers"] == 2
        config.update_settings({"local_max_servers": 1})
        await localengine.ensure_model("a")
        assert running_models() == ["a"]
    finally:
        await localengine.stop_server()


async def test_each_instance_keeps_its_own_log(engine: int) -> None:
    make_model("a")
    make_model("b")
    try:
        await localengine.ensure_model("a")
        await localengine.ensure_model("b")
        await asyncio.sleep(0.1)  # let the reader threads drain the start-up lines
        port_a = localengine.server_state("a")["port"]
        port_b = localengine.server_state("b")["port"]
        log_a = localengine.server_log("a")
        log_b = localengine.server_log("b")
        assert any(f":{port_a} " in line and "a.gguf" in line for line in log_a)
        assert any(f":{port_b} " in line and "b.gguf" in line for line in log_b)
        assert not any("b.gguf" in line for line in log_a)
        assert not any("a.gguf" in line for line in log_b)
        assert len(localengine.server_log("a", 1)) == 1
        assert localengine.server_log() == log_b  # no model: the most recently used
        localengine.touch("a")
        assert localengine.server_log() == localengine.server_log("a")
        assert localengine.server_log("nope") == []
        await localengine.stop_server("a")
        assert localengine.server_log("a") == []
        assert localengine.server_log() == localengine.server_log("b")
    finally:
        await localengine.stop_server()


async def test_the_summary_server_field_follows_the_pool(engine: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """``LocalStatus.server`` keeps an older UI working: one record summarising the pool."""
    make_model("a")
    make_model("b")
    make_model("broken")
    summary = localengine.server_state()
    assert summary["status"] == "stopped" and summary["model"] is None and summary["port"] == engine
    try:
        await localengine.ensure_model("a")
        await localengine.ensure_model("b")
        summary = localengine.server_state()
        assert summary["status"] == "running" and summary["model"] == "b"  # the most recently used
        localengine.touch("a")
        assert localengine.server_state()["model"] == "a"
        assert localengine.server_state()["port"] == localengine.server_state("a")["port"]

        # A failed start beside running instances: the summary stays `running`…
        monkeypatch.setattr(localengine, "START_TIMEOUT", 0.05)
        monkeypatch.setattr(localengine, "HEALTH_INTERVAL", 0.02)
        with pytest.raises(localengine.LocalError):
            await localengine.start_server("broken")
        assert localengine.server_state()["status"] == "running"
        assert [s["status"] for s in localengine.servers()] == ["running", "running", "error"]
        # …and becomes `error` once nothing runs, `stopped` once the row is cleared.
        await localengine.stop_server("a")
        await localengine.stop_server("b")
        summary = localengine.server_state()
        assert summary["status"] == "error" and summary["model"] == "broken"
        assert "did not answer /health" in summary["error"]
        await localengine.stop_server("broken")
        assert localengine.server_state()["status"] == "stopped"
    finally:
        await localengine.stop_server()


# --------------------------------------------------------------------------- #
# Provider wiring: registry, catalog payload, tiers, pricing, prompts
# --------------------------------------------------------------------------- #


def test_provider_meta_and_pricing(engine: int) -> None:
    meta = catalog.provider_meta("local")
    assert meta["name"] == "Built-in (llama.cpp)"
    assert meta["kind"] == "local" and meta["connect"] == "builtin"
    assert meta["needs"] is None and meta["key_field"] == "" and meta["free_tier"] is True
    assert meta["key_url"] == "https://github.com/ggml-org/llama.cpp/releases"
    assert meta["docs_url"] == "https://github.com/ggml-org/llama.cpp/tree/master/tools/server"
    assert meta["notes"] and len(meta["steps"]) >= 3
    ids = catalog.provider_ids()
    assert ids.index("local") == ids.index("deepseek") + 1
    assert ids.index("local") == ids.index("ollama") - 1
    assert catalog.DEFAULT_CATALOG["local"] == {}
    assert pricing.price_for("local", "Qwen2.5-7B-Instruct-Q4_K_M") == (0.0, 0.0)
    assert pricing.estimate_cost("local", "anything", 1000, 1000) == 0.0
    assert catalog._base_url_for("local") == f"http://127.0.0.1:{engine}/v1"  # noqa: SLF001
    assert "local" in registry.provider_names()


def test_models_payload_lists_local_as_configured(engine: int, client: TestClient) -> None:
    make_model("tiny")
    make_model("Qwen3-8B-Q4_K_M")
    payload = client.get("/api/models").json()
    providers = {p["id"]: p for p in payload["providers"]}
    local = providers["local"]
    assert local["configured"] is True
    assert local["reachable"] is True
    assert local["error"] is None
    assert local["kind"] == "local" and local["connect"] == "builtin" and local["free_tier"] is True
    assert local["name"] == "Built-in (llama.cpp)"
    assert [m["id"] for m in local["models"]] == ["Qwen3-8B-Q4_K_M", "tiny"]
    qwen = local["models"][0]
    assert qwen["label"] == "Qwen3 8B"
    assert qwen["input_price_per_m"] == 0.0
    assert qwen["context_length"] == 8192
    assert "tools" in qwen["tags"] and "local" in qwen["tags"]
    assert qwen["vision"] is False
    assert local["accounts"][0]["id"] == "default" and local["accounts"][0]["configured"] is True
    assert local["tiers"] == {"local": "Qwen3-8B-Q4_K_M"}
    assert local["base_url"] == f"http://127.0.0.1:{engine}/v1"
    # The order in the payload: right after deepseek, before ollama.
    order = [p["id"] for p in payload["providers"]]
    assert order.index("local") == order.index("deepseek") + 1

    # The tier suggestion maps `local` to the tool-capable model.
    assert payload["tier_suggestions"]["local"] == "local:Qwen3-8B-Q4_K_M"
    assert tiers.suggest_tier_models(payload)["local"] == "local:Qwen3-8B-Q4_K_M"
    assert client.get("/api/models/suggest-tiers").json()["tier_models"]["local"] == "local:Qwen3-8B-Q4_K_M"

    # Unconfigured (no models): listed, not configured, nothing attempted.
    for path in localengine.models_dir().iterdir():
        path.unlink()
    catalog.reset_cache()
    local = {p["id"]: p for p in client.get("/api/models").json()["providers"]}["local"]
    assert local["configured"] is False and local["reachable"] is None and local["models"] == []


def test_tier_suggestions_prefer_local_and_tool_capable_models() -> None:
    payload = {
        "default_model": "anthropic:claude-sonnet-4-5",
        "providers": [
            {"id": "ollama", "configured": True, "models": [{"id": "qwen3:8b"}]},
            {
                "id": "local",
                "configured": True,
                "models": [
                    {"id": "DeepSeek-R1-Distill-Qwen-7B-Q4_K_M", "tags": ["local", "reasoning"]},
                    {"id": "Qwen2.5-7B-Instruct-Q4_K_M", "tags": ["local", "tools"]},
                ],
            },
        ],
    }
    assert tiers.LOCAL_PREFERENCE == ("local", "ollama", "lmstudio")
    suggestions = tiers.suggest_tier_models(payload)
    assert suggestions["local"] == "local:Qwen2.5-7B-Instruct-Q4_K_M"
    assert "standard" not in suggestions  # local models are never suggested for cloud tiers

    payload["providers"][1]["models"] = [{"id": "DeepSeek-R1-Distill-Qwen-7B-Q4_K_M", "tags": ["local"]}]
    assert tiers.suggest_tier_models(payload)["local"] == "local:DeepSeek-R1-Distill-Qwen-7B-Q4_K_M"
    payload["providers"][1]["configured"] = False
    assert tiers.suggest_tier_models(payload)["local"] == "ollama:qwen3:8b"


def test_the_administrator_prompt_mentions_local_models() -> None:
    from agentdesk.runtime import administrator

    assert prompts.local_models_section({"kind": "administrator"}) == prompts.LOCAL_MODELS_HINT
    assert prompts.local_models_section({"kind": "worker"}) == ""
    assert prompts.local_models_section({"kind": "concierge"}) == ""
    assert "operate_agentdesk local_status" in administrator.planning_system_prompt()
    assert "`local:<model>`" in administrator.planning_system_prompt()


# --------------------------------------------------------------------------- #
# The router
# --------------------------------------------------------------------------- #


def test_status_hardware_and_engine_endpoints(engine: int, client: TestClient) -> None:
    make_model("tiny")
    body = client.get("/api/local").json()
    assert set(body) == {
        "engine",
        "server",
        "servers",
        "pool",
        "hardware",
        "models",
        "downloads",
        "catalog",
        "engine_dir",
        "models_dir",
        "settings",
    }
    assert body["engine"]["installed"] is True and body["engine"]["source"] == "setting"
    assert body["server"]["status"] == "stopped" and body["server"]["port"] == engine
    assert body["server"]["idle_stop_minutes"] == 30
    assert set(body["server"]) == set(localengine.SERVER_KEYS)
    assert body["servers"] == []
    assert body["pool"] == {
        "budget_bytes": 64 * 1024**3,
        "budget_gb": 64.0,
        "usage_bytes": 0,
        "usage_gb": 0.0,
        "max_servers": 8,
        "running": [],
        "pinned": [],
        "ram_gb": localengine.hardware()["ram_gb"],
    }
    assert [m["id"] for m in body["models"]] == ["tiny"]
    assert body["models"][0]["pinned"] is False
    assert body["models"][0]["memory_estimate_bytes"] == localengine.memory_estimate("tiny")
    assert body["downloads"] == []
    assert body["catalog"][0]["id"] == localengine.LOCAL_CATALOG[0]["id"]
    assert body["engine_dir"] == str(localengine.engine_dir())
    assert body["models_dir"] == str(localengine.models_dir())
    assert body["settings"] == {
        "port": engine,
        "context": 8192,
        "gpu_layers": 99,
        "threads": 0,
        "parallel": 1,
        "auto_start": True,
        "idle_stop_minutes": 30,
        "extra_args": "",
        "server_binary": f"{sys.executable} {SCRIPT}",
        "max_servers": 0,
        "memory_budget_gb": 64.0,
        "admission_timeout": 120,
    }
    assert client.get("/api/local/pool").json() == body["pool"]
    assert client.get("/api/local/servers").json() == []
    hardware = client.get("/api/local/hardware").json()
    assert {"os", "arch", "cpu_count", "ram_gb", "gpu", "gpu_name", "recommended_max_gb"} == set(hardware)
    assert client.get("/api/local/engine").json() == localengine.engine_status()


def test_engine_install_and_remove_endpoints(engine: int, client: TestClient, web: FakeWeb, monkeypatch: pytest.MonkeyPatch) -> None:
    config.update_settings({"local_server_binary": ""})
    monkeypatch.setattr(localengine.shutil, "which", lambda name: None)
    publish_release(web, "b7100")
    response = client.post("/api/local/engine/install", json={})
    assert response.status_code == 200
    started = response.json()
    assert started["installing"] is True
    assert started["install"]["status"] in ("resolving", "downloading", "extracting", "done")
    wait_until_sync(lambda: not client.get("/api/local/engine").json()["installing"], what="the install")
    engine_status = client.get("/api/local/engine").json()
    assert engine_status["installed"] is True
    assert engine_status["source"] == "download"
    assert engine_status["version"] == "b7100"
    assert engine_status["install"]["status"] == "done"

    monkeypatch.setattr(localengine, "installing", lambda: True)
    busy = client.post("/api/local/engine/install", json={"version": "b7100"})
    assert busy.status_code == 409
    assert "already running" in busy.json()["detail"]
    removed_while_busy = client.delete("/api/local/engine")
    assert removed_while_busy.status_code == 409
    monkeypatch.setattr(localengine, "installing", lambda: False)

    removed = client.delete("/api/local/engine")
    assert removed.status_code == 200
    assert removed.json()["installed"] is False
    assert not localengine.installed_binary_path().exists()


def test_catalog_models_download_and_import_endpoints(engine: int, client: TestClient, web: FakeWeb, tmp_path: Path) -> None:
    listing = client.get("/api/local/catalog").json()
    assert [e["id"] for e in listing] == [e["id"] for e in localengine.LOCAL_CATALOG]
    assert {"downloaded", "downloading", "fit", "hf_url", "size_label"} <= set(listing[0])
    assert client.get("/api/local/models").json() == []

    assert client.post("/api/local/models/download", json={}).status_code == 400
    assert client.post("/api/local/models/download", json={"repo": "a/b"}).status_code == 400
    assert client.post("/api/local/models/download", json={"catalog_id": "nope"}).status_code == 404

    url = hf("someone/Model-GGUF", "Model-Q4_K_M.gguf")
    web.files[url] = os.urandom(20 * CHUNK)
    web.delay = 0.02
    response = client.post("/api/local/models/download", json={"repo": "someone/Model-GGUF", "file": "Model-Q4_K_M.gguf"})
    assert response.status_code == 200
    download = response.json()
    assert download["status"] in ("queued", "downloading")
    assert set(download) == set(localengine.DOWNLOAD_KEYS)
    assert client.post("/api/local/models/download", json={"url": url}).status_code == 409
    listed = client.get("/api/local/downloads").json()
    assert [d["id"] for d in listed] == [download["id"]]
    downloading = client.get("/api/local/catalog").json()
    assert all(e["downloading"] is None for e in downloading)  # not a catalog file

    cancelled = client.delete(f"/api/local/downloads/{download['id']}")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert client.delete("/api/local/downloads/nope").status_code == 404
    assert (localengine.models_dir() / "Model-Q4_K_M.gguf.part").exists()

    web.delay = 0.0
    entry = localengine.catalog_entry("llama-3.2-1b")
    web.files[hf(entry["repo"], entry["file"])] = os.urandom(3 * CHUNK)
    response = client.post("/api/local/models/download", json={"catalog_id": "llama-3.2-1b"})
    assert response.status_code == 200
    queued = response.json()
    wait_until_sync(lambda: finished(queued["id"]), what="the catalog download")
    assert client.get("/api/local/downloads").json()[-1]["status"] == "done"
    catalog_row = next(e for e in client.get("/api/local/catalog").json() if e["id"] == "llama-3.2-1b")
    assert catalog_row["downloaded"] is True and catalog_row["downloading"] is None
    assert [m["id"] for m in client.get("/api/local/models").json()] == ["Llama-3.2-1B-Instruct-Q4_K_M"]

    assert client.post("/api/local/models/import", json={}).status_code == 400
    assert client.post("/api/local/models/import", json={"path": str(tmp_path / "nope.gguf")}).status_code == 400
    source = tmp_path / "Outside-Q4_K_M.gguf"
    source.write_bytes(b"GGUF" + b"\0" * 64)
    imported = client.post("/api/local/models/import", json={"path": str(source)})
    assert imported.status_code == 200
    assert imported.json()["id"] == "Outside-Q4_K_M"
    assert set(imported.json()) >= {"id", "file", "path", "size_bytes", "size_label", "fit", "loaded", "vision", "tags"}
    assert Path(imported.json()["path"]).is_symlink()
    assert client.post("/api/local/models/import", json={"path": str(source)}).status_code == 409
    copied_source = tmp_path / "Copied-Q4_K_M.gguf"
    copied_source.write_bytes(b"GGUF" + b"\0" * 64)
    copied = client.post("/api/local/models/import", json={"path": str(copied_source), "mode": "copy"})
    assert copied.status_code == 200 and not Path(copied.json()["path"]).is_symlink()
    assert {m["id"] for m in client.get("/api/local/models").json()} == {
        "Llama-3.2-1B-Instruct-Q4_K_M",
        "Outside-Q4_K_M",
        "Copied-Q4_K_M",
    }


def test_server_delete_and_test_endpoints(engine: int, client: TestClient) -> None:
    make_model("tiny")
    assert client.post("/api/local/server/start", json={}).status_code == 400
    assert client.post("/api/local/server/start", json={"model": "nope"}).status_code == 400
    assert client.delete("/api/local/models/nope").status_code == 404

    started = client.post("/api/local/server/start", json={"model": "tiny"})
    assert started.status_code == 200
    state = started.json()
    assert state["status"] == "running" and state["model"] == "tiny" and state["port"] == engine
    assert alive(state["pid"])
    assert state["pinned"] is False and state["active_requests"] == 0
    assert client.get("/api/local").json()["server"]["status"] == "running"
    assert client.get("/api/local/models").json()[0]["loaded"] is True
    # The provider's model list follows the server state (its cache is dropped on changes).
    local = {p["id"]: p for p in client.get("/api/models").json()["providers"]}["local"]
    assert "loaded" in local["models"][0]["tags"]

    log = client.get("/api/local/server/log?n=5").json()
    assert isinstance(log["lines"], list) and 1 <= len(log["lines"]) <= 5
    assert any("fake-llama-server" in line for line in client.get("/api/local/server/log").json()["lines"])
    assert client.get("/api/local/server/log?model=tiny&n=3").json()["lines"] == localengine.server_log("tiny", 3)
    assert client.get("/api/local/server/log?model=nope").json() == {"lines": []}

    verdict = client.post("/api/local/test", json={"model": "tiny"}).json()
    assert verdict["ok"] is True and verdict["model"] == "local:tiny" and verdict["reply"] == "echo: ping"
    assert isinstance(verdict["latency_ms"], int)
    default = client.post("/api/local/test", json={}).json()
    assert default["ok"] is True and default["model"] == "local:tiny"  # the loaded model
    missing = client.post("/api/local/test", json={"model": "nope"}).json()
    assert missing["ok"] is False and "No local model 'nope'" in missing["error"]
    # The generic models/test endpoint answers the same way for a `local:` spec.
    generic = client.post("/api/models/test", json={"model": "local:tiny"}).json()
    assert generic["ok"] is True and generic["model"] == "local:tiny" and generic["reply"] == "echo: ping"

    # A second model beside the first — the test endpoint runs it next to `tiny`.
    make_model("tiny2")
    beside = client.post("/api/local/test", json={"model": "tiny2"}).json()
    assert beside["ok"] is True and beside["model"] == "local:tiny2"
    listed = client.get("/api/local/servers").json()
    assert [s["model"] for s in listed] == ["tiny", "tiny2"]
    assert listed[0]["port"] == engine and listed[1]["port"] > engine
    assert client.get("/api/local/pool").json()["running"] == ["tiny", "tiny2"]

    assert client.delete("/api/local/models/tiny").status_code == 409
    forced = client.delete("/api/local/models/tiny?force=1")
    assert forced.status_code == 200 and forced.json()["ok"] is True
    assert client.get("/api/local").json()["server"]["status"] == "running"  # tiny2 still serves
    assert [m["id"] for m in client.get("/api/local/models").json()] == ["tiny2"]
    assert [s["model"] for s in client.get("/api/local/servers").json()] == ["tiny2"]
    assert not alive(state["pid"])

    stopped = client.post("/api/local/server/stop", json={"model": "tiny2"})
    assert stopped.status_code == 200 and stopped.json() == {"ok": True, "stopped": ["tiny2"]}
    assert not alive(listed[1]["pid"])
    assert client.post("/api/local/server/stop").json() == {"ok": True, "stopped": []}  # idempotent
    assert client.get("/api/local").json()["server"]["status"] == "stopped"
    local = {p["id"]: p for p in client.get("/api/models").json()["providers"]}["local"]
    assert "loaded" not in local["models"][0]["tags"]

    # start with pin, stop-all, and the pin endpoint.
    pinned = client.post("/api/local/server/start", json={"model": "tiny2", "pin": True}).json()
    assert pinned["status"] == "running" and pinned["pinned"] is True
    assert client.get("/api/local/pool").json()["pinned"] == ["tiny2"]
    assert client.get("/api/local/models").json()[0]["pinned"] is True
    unpinned = client.post("/api/local/models/tiny2/pin", json={"pinned": False})
    assert unpinned.status_code == 200
    assert unpinned.json()["status"] == "running" and unpinned.json()["pinned"] is False
    assert client.post("/api/local/models/tiny2/pin", json={}).status_code == 400
    assert client.post("/api/local/models/nope/pin", json={"pinned": True}).status_code == 404
    make_model("cold")
    cold = client.post("/api/local/models/cold/pin", json={"pinned": True})
    assert cold.status_code == 200 and cold.json() == {"model": "cold", "pinned": True, "running": False}
    assert client.get("/api/local/pool").json()["pinned"] == ["cold"]
    assert client.post("/api/local/server/stop", json={}).json() == {"ok": True, "stopped": ["tiny2"]}
    assert not alive(pinned["pid"])
    assert client.get("/api/local/servers").json() == []


def test_server_start_without_an_engine_is_409(engine: int, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    make_model("tiny")
    config.update_settings({"local_server_binary": ""})
    monkeypatch.setattr(localengine.shutil, "which", lambda name: None)
    response = client.post("/api/local/server/start", json={"model": "tiny"})
    assert response.status_code == 409
    assert "not installed" in response.json()["detail"]
    verdict = client.post("/api/local/test", json={}).json()
    assert verdict["ok"] is False and "not installed" in verdict["error"]
    assert client.post("/api/local/test", json={"model": "nope"}).json()["ok"] is False


def test_the_app_shutdown_stops_a_server_started_over_http(engine: int, data_dir: Path) -> None:
    from agentdesk.app import create_app

    make_model("tiny")
    make_model("tiny2")
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        state = client.post("/api/local/server/start", json={"model": "tiny"}).json()
        second = client.post("/api/local/server/start", json={"model": "tiny2"}).json()
        assert state["status"] == "running" and alive(state["pid"])
        assert second["status"] == "running" and alive(second["pid"])
    time.sleep(0.1)
    assert not alive(state["pid"]) and not alive(second["pid"])
    assert localengine.server_state()["status"] == "stopped"
    assert localengine.servers() == []


# --------------------------------------------------------------------------- #
# operate_agentdesk
# --------------------------------------------------------------------------- #


@pytest.fixture()
def admin(engine: int) -> dict[str, Any]:
    return db.with_session(store.ensure_core_agents)["administrator"]


async def call(agent: dict[str, Any], action: str, **params: Any) -> dict[str, Any]:
    ctx = tools.ToolContext(agent=agent)
    raw = await tools.execute(ctx, "operate_agentdesk", {"action": action, "params": params})
    assert not raw.startswith("[error]"), raw
    return json.loads(raw)


def test_local_actions_are_catalogued_and_delete_is_destructive(admin: dict[str, Any]) -> None:
    names = {
        "local_status",
        "local_install_engine",
        "local_download",
        "local_start",
        "local_stop",
        "local_pin",
        "local_delete_model",
    }
    assert names <= set(operate.ACTIONS)
    assert names <= set(operate.action_names())
    areas = dict(operate.AREAS)
    assert [action for action, _, _ in areas["local models"]] == [
        "local_status",
        "local_install_engine",
        "local_download",
        "local_start",
        "local_stop",
        "local_pin",
        "local_delete_model",
    ]
    params = {action: params for action, params, _ in areas["local models"]}
    assert params["local_start"] == "{model, pin?}"
    assert params["local_stop"] == "{model?}"
    assert params["local_pin"] == "{model, pinned}"
    assert "- local models:" in operate.description()
    assert operate.is_destructive("local_delete_model") is True
    assert "local_delete_model" in operate.DESTRUCTIVE_ACTIONS
    for action in names - {"local_delete_model"}:
        assert operate.is_destructive(action) is False, action

    config.update_settings({"approval_mode": "risky"})
    reason = approvals.reason_for("operate_agentdesk", {"action": "local_delete_model", "params": {"model": "tiny"}})
    assert reason and "local_delete_model" in reason
    assert approvals.reason_for("operate_agentdesk", {"action": "local_status"}) is None
    assert approvals.reason_for("operate_agentdesk", {"action": "local_start", "params": {"model": "tiny"}}) is None
    assert approvals.reason_for("operate_agentdesk", {"action": "local_pin", "params": {"model": "tiny", "pinned": 1}}) is None
    config.update_settings({"approval_mode": "off"})

    # The tool doc and the Administrator's prompt know about the pool.
    from agentdesk.runtime import tooldocs

    body = tooldocs.markdown_for("operate_agentdesk")
    assert "`local_pin`" in body and "`local_stop` (`model?`" in body
    assert prompts.LOCAL_POOL_HINT in prompts.LOCAL_MODELS_HINT
    assert "`local_pin`" in prompts.local_models_section({"kind": "administrator"})


async def test_operate_local_status_start_stop_and_delete(admin: dict[str, Any]) -> None:
    make_model("tiny")
    make_model("tiny2")
    status = await call(admin, "local_status")
    assert status["ok"] is True
    assert status["engine"]["installed"] is True and status["engine"]["source"] == "setting"
    assert status["server"]["status"] == "stopped"
    assert status["servers"] == []
    assert status["pool"] == {"budget_gb": 64.0, "usage_gb": 0.0, "max_servers": 8, "running": [], "pinned": []}
    assert [m["spec"] for m in status["models"]] == ["local:tiny", "local:tiny2"]
    assert status["models"][0]["loaded"] is False and status["models"][0]["pinned"] is False
    assert status["models"][0]["memory_estimate_bytes"] == localengine.memory_estimate("tiny")
    assert status["hardware"]["os"] == localengine.platform_info()["os"]
    assert status["catalog"] and all("id" in e and "fit" in e for e in status["catalog"])
    assert "local:<model id>" in status["note"] and "pinned" in status["note"]

    try:
        started = await call(admin, "local_start", model="local:tiny")
        assert started["ok"] is True
        assert started["server"]["status"] == "running" and started["server"]["model"] == "tiny"
        assert started["server"]["pinned"] is False and started["server"]["active_requests"] == 0
        second = await call(admin, "local_start", model="tiny2", pin=True)
        assert second["server"]["status"] == "running" and second["server"]["pinned"] is True
        status = await call(admin, "local_status")
        assert [m["loaded"] for m in status["models"]] == [True, True]
        assert [s["model"] for s in status["servers"]] == ["tiny", "tiny2"]
        assert status["servers"][0]["port"] != status["servers"][1]["port"]
        assert status["pool"]["running"] == ["tiny", "tiny2"] and status["pool"]["pinned"] == ["tiny2"]
        assert status["pool"]["usage_gb"] > 0

        blocked = await call(admin, "local_delete_model", model="tiny")
        assert blocked["ok"] is False and "loaded" in blocked["error"]

        # local_pin toggles the flag on a running model and on a cold one.
        unpinned = await call(admin, "local_pin", model="local:tiny2", pinned=False)
        assert unpinned == {"ok": True, "action": "local_pin", "model": "tiny2", "pinned": False, "running": True, "pinned_models": []}
        make_model("cold")
        cold = await call(admin, "local_pin", model="cold", pinned=True)
        assert cold["running"] is False and cold["pinned_models"] == ["cold"]
        assert (await call(admin, "local_pin", model="nope", pinned=True))["ok"] is False
        assert "pinned is required" in (await call(admin, "local_pin", model="cold"))["error"]

        # local_stop with a model stops just that one; without, everything.
        stopped = await call(admin, "local_stop", model="tiny")
        assert stopped["ok"] is True and stopped["stopped"] == ["tiny"]
        assert stopped["server"]["status"] == "running" and stopped["server"]["model"] == "tiny2"
        stopped = await call(admin, "local_stop")
        assert stopped["ok"] is True and stopped["stopped"] == ["tiny2"]
        assert stopped["server"]["status"] == "stopped"
        assert (await call(admin, "local_status"))["servers"] == []
    finally:
        await localengine.stop_server()
    localengine.set_pinned("cold", False)
    (localengine.models_dir() / "cold.gguf").unlink()
    (localengine.models_dir() / "tiny2.gguf").unlink()

    deleted = await call(admin, "local_delete_model", model="tiny")
    assert deleted["ok"] is True and deleted["deleted"] == "tiny" and deleted["removed"] == ["tiny.gguf"]
    assert localengine.list_models() == []
    missing = await call(admin, "local_delete_model", model="tiny")
    assert missing["ok"] is False and "No local model" in missing["error"]
    bad_start = await call(admin, "local_start", model="nope")
    assert bad_start["ok"] is False and "No local model 'nope'" in bad_start["error"]
    assert "model is required" in (await call(admin, "local_start"))["error"]


async def test_operate_local_download_and_install(admin: dict[str, Any], web: FakeWeb) -> None:
    entry = localengine.catalog_entry("llama-3.2-3b")
    web.files[hf(entry["repo"], entry["file"])] = os.urandom(2 * CHUNK)
    started = await call(admin, "local_download", catalog_id="llama-3.2-3b")
    assert started["ok"] is True
    assert started["model"] == "Llama-3.2-3B-Instruct-Q4_K_M"
    assert started["status"] in ("queued", "downloading")
    await wait_until(lambda: finished(started["download_id"]), what="the download")
    status = await call(admin, "local_status")
    assert [m["id"] for m in status["models"]] == ["Llama-3.2-3B-Instruct-Q4_K_M"]
    assert status["downloads"] == []  # finished ones are not listed
    assert "llama-3.2-3b" not in {e["id"] for e in status["catalog"]}  # downloaded rows drop out

    empty = await call(admin, "local_download")
    assert empty["ok"] is False and "catalog_id" in empty["error"]
    missing = await call(admin, "local_download", repo="x/y", file="nope.gguf")
    assert missing["ok"] is True
    await wait_until(lambda: finished(missing["download_id"]), what="the 404")
    status = await call(admin, "local_status")
    assert status["downloads"][0]["status"] == "error" and "x/y has no file nope.gguf" in status["downloads"][0]["error"]

    config.update_settings({"local_server_binary": ""})
    publish_release(web, "b7200")
    install = await call(admin, "local_install_engine")
    assert install["ok"] is True and install["installing"] is True
    await localengine._install_task  # noqa: SLF001
    busy_free = await call(admin, "local_status")
    assert busy_free["engine"]["installed"] is True and busy_free["engine"]["version"] == "b7200"
