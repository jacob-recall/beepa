# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0"]
# ///
"""Exercise the desktop MCP protocol and real enroll HTTP handler with a synthetic worker."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MASTER = Path(__file__).resolve().parents[2] / "master"
CONNECTOR = str(MASTER / "recruiting_mcp.py")
sys.path.insert(0, str(MASTER))
import enroll
import recruiting_mcp as reader


def check_child(event, args):
    # Check before exec. This fixture owns its server address and has no reason
    # to launch a desktop CLI to look up a machine's connector registration.
    if event in {"subprocess.Popen", "os.posix_spawn"}:
        executable, argv = args[:2]
        if executable != sys.executable or argv[1:2] != [CONNECTOR]:
            raise AssertionError(f"Unexpected qualification subprocess: {executable}")


def check_setup_recovery(directory):
    root = Path(directory)
    credential = root / "reader.token"
    config = root / "recruiting-reader.local.json"
    with patch.object(reader, "STATE", root), patch.object(reader, "CREDENTIAL", credential):
        with patch.object(reader.os, "fsync", side_effect=OSError("interrupted write")):
            try:
                reader.configure("research")
            except OSError as error:
                assert str(error) == "interrupted write"
            else:
                raise AssertionError("Setup unexpectedly published an interrupted write")
        assert not credential.exists() and not config.exists()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(reader.configure, ["research"] * 8))
        original = credential.read_bytes()
        settings = json.loads(config.read_text())
        assert settings == {"list_id": "research", "token_sha256": hashlib.sha256(original.strip()).hexdigest()}
        assert all(path.stat().st_mode & 0o077 == 0 for path in (config, credential))
        try:
            reader.configure("another-list")
        except ValueError as error:
            assert "different scope" in str(error)
        else:
            raise AssertionError("A competing setup changed the reader scope")
        assert credential.read_bytes() == original and json.loads(config.read_text()) == settings


async def qualify(directory):
    seen = []

    def worker(request):
        assert request["list_id"] == (None if request["action"] == "central_messenger_usage" else "research") and request["hosted_reader"] is True
        seen.append(request)
        if request["action"] == "candidate_roster":
            return {"candidates": [{"binding_id": "dev"}], "after": None}
        if request["action"] == "central_messenger_usage":
            return {"total_shared_conversations": 1, "page_accounts": [{"owner":"fixture", "messages":3}], "after":None}
        assert request["binding_id"] == "dev" and request["query"] == "beta"
        return {"conversations": [{"messages": [{"event_id": "$synthetic", "text": "The beta is live."}]}]}

    with patch.object(enroll, "DATA_DIR", directory), patch.object(enroll, "_control_request", side_effect=worker):
        http = ThreadingHTTPServer(("127.0.0.1", 0), enroll._make_handler())
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"PATH": directory, "HOME": directory, "BEEPA_MASTER_STATE_DIR": directory,
                   "BEEPA_READER_TOKEN_FILE": str(Path(directory) / "operator" / "reader.token"),
                   "BEEPA_READER_PORT": str(http.server_port)}
            for _ in range(2):
                subprocess.run([sys.executable, CONNECTOR, "--configure", "research", "--configure-usage"], check=True, env=env)
            async with stdio_client(StdioServerParameters(command=sys.executable, args=[CONNECTOR], env=env)) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    assert {tool.name for tool in tools} == {"candidate_roster", "candidate_evidence", "central_messenger_usage"}
                    assert all(tool.annotations.readOnlyHint for tool in tools)
                    roster = await session.call_tool("candidate_roster", {})
                    assert not roster.isError and "dev" in roster.content[0].text
                    history = await session.call_tool("candidate_evidence", {"binding_id":"dev", "query":"beta"})
                    assert not history.isError and "$synthetic" in history.content[0].text
                    usage = await session.call_tool("central_messenger_usage", {})
                    assert not usage.isError and "total_shared_conversations" in usage.content[0].text
                    (Path(directory) / "recruiting-reader.local.json").write_text(json.dumps({}))
                    denied = await session.call_tool("candidate_roster", {})
                    assert denied.isError and len(seen) == 3
        finally:
            http.shutdown()
            http.server_close()
            thread.join()


sys.addaudithook(check_child)
# Simulate the launch request in Python's audit dispatcher. This exercises the
# installed hook without asking the OS to resolve or start a desktop binary.
try:
    sys.audit("subprocess.Popen", "codex", ["codex", "mcp", "get", "beepa-conversations"], None, {})
except AssertionError as error:
    assert "Unexpected qualification subprocess" in str(error)
else:
    raise AssertionError("A registration lookup escaped the qualification guard")
with tempfile.TemporaryDirectory() as directory:
    check_setup_recovery(directory)
with tempfile.TemporaryDirectory() as directory:
    asyncio.run(qualify(directory))
print("Private stdio discovery, roster, topic evidence and reader revocation passed.")
