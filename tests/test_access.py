"""Who gets in, and with what: the two tokens, the bridge handshake, and the setup check."""

import json
from pathlib import Path

import pytest

pytest.importorskip("pipecat")

from fastapi.testclient import TestClient  # noqa: E402
from helpers import start_call  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402
from test_channels import FakeLLM, FakeTTS, PassThrough  # noqa: E402

from voiceagentme import checks  # noqa: E402
from voiceagentme.channels import bridge as bridge_module  # noqa: E402
from voiceagentme.channels import server as server_module  # noqa: E402
from voiceagentme.channels.auth import Role, refusal  # noqa: E402
from voiceagentme.cli import main  # noqa: E402
from voiceagentme.config import Settings  # noqa: E402
from voiceagentme.voice import pipeline as pipeline_module  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "me" / "about-me.example.md"
KEYS = ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "TWILIO_AUTH_TOKEN", "OWNER_TOKEN", "BRIDGE_TOKEN")


@pytest.fixture
def settings(tmp_path) -> Settings:
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    s = Settings.model_validate({"owner": {"name": "Alex Rivera"}, "llm": {"prewarm": False}, "notify": {"summarize": False}})
    s.root = tmp_path
    return s


@pytest.fixture
def client(settings, monkeypatch) -> TestClient:
    monkeypatch.setattr(pipeline_module, "make_stt", lambda cfg, **options: PassThrough())
    monkeypatch.setattr(pipeline_module, "make_tts", lambda cfg: FakeTTS())
    monkeypatch.setattr(pipeline_module, "make_llm", lambda settings, prompt: FakeLLM())
    monkeypatch.setenv("OWNER_TOKEN", "the-owner-token")
    monkeypatch.setenv("BRIDGE_TOKEN", "the-bridge-token")
    return TestClient(server_module.create_app(settings))


def refused(client, **start) -> tuple[int, str]:
    """Try to start a conversation; return the close code and reason it was refused with."""
    with client.websocket_connect("/bridge/ws") as ws:
        ws.send_text(json.dumps({"type": "start", **start}))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    return closed.value.code, closed.value.reason


# --- two tokens, neither good for the other's job -----------------------------------------------


def test_each_kind_of_client_needs_its_own_token(client):
    # A bridge that vouches for callers presents the bridge token...
    with client.websocket_connect("/bridge/ws") as ws:
        ready = start_call(ws, token="the-bridge-token", channel="discord", caller={"id": "1", "name": "bob"})
        assert set(ready) == {"type", "v", "call"}
    # ...and your own clients, which choose what a conversation may hear, the owner token.
    for channel in ("desktop", "web"):
        with client.websocket_connect("/bridge/ws") as ws:
            start_call(ws, token="the-owner-token", channel=channel)

    # Swapped, neither works, and the refusal says which one was expected.
    assert refused(client, token="the-owner-token", channel="discord") == (1008, "that's the OWNER_TOKEN; this needs the BRIDGE_TOKEN")
    for channel in ("desktop", "web"):
        assert refused(client, token="the-bridge-token", channel=channel) == (1008, "that's the BRIDGE_TOKEN; this needs the OWNER_TOKEN")
    # A bridge can't promote itself by naming a channel it hasn't the token for,
    # and a channel nobody has heard of is treated as a bridge.
    assert refused(client, token="the-bridge-token", channel="web", test_tier="trusted")[0] == 1008
    assert refused(client, token="the-owner-token", channel="my-sip-gateway")[0] == 1008

    for token in ("nope", "", None):
        assert refused(client, token=token, channel="discord") == (1008, "wrong or missing token")
    assert refused(client, channel="desktop") == (1008, "wrong or missing token")


def test_a_bridge_token_cannot_touch_your_status_or_messages(client):
    owner = {"Authorization": "Bearer the-owner-token"}
    bridge = {"Authorization": "Bearer the-bridge-token"}
    assert client.get("/owner/status", headers=owner).status_code == 200
    for method, path in (("GET", "/owner/status"), ("POST", "/owner/status"), ("DELETE", "/owner/status"), ("GET", "/owner/messages"), ("POST", "/owner/messages/done")):
        answer = client.request(method, path, headers=bridge, json={"text": "hacked", "all": True} if method == "POST" else None)
        assert answer.status_code == 401, (method, path)
        assert answer.json()["detail"] == "That's the BRIDGE_TOKEN; this needs the OWNER_TOKEN"
    assert client.get("/owner/status", headers=owner).json() == {"lines": []}  # nothing was set


def test_without_a_token_configured_nothing_gets_in(client, monkeypatch):
    monkeypatch.delenv("OWNER_TOKEN")
    assert refused(client, token="", channel="desktop") == (1008, "OWNER_TOKEN isn't set on the agent")
    assert refused(client, token="the-bridge-token", channel="web")[1] == "OWNER_TOKEN isn't set on the agent"
    answer = client.get("/owner/status", headers={"Authorization": "Bearer "})
    assert answer.status_code == 503 and answer.json()["detail"] == "OWNER_TOKEN isn't set on the agent"
    with client.websocket_connect("/bridge/ws") as ws:  # the bridge side is unaffected
        start_call(ws, token="the-bridge-token", channel="discord")

    monkeypatch.delenv("BRIDGE_TOKEN")
    assert refused(client, token="", channel="discord") == (1008, "BRIDGE_TOKEN isn't set on the agent")


def test_token_check_itself(monkeypatch):
    monkeypatch.setenv("OWNER_TOKEN", " mine ")  # stray spaces from a .env file don't count
    monkeypatch.setenv("BRIDGE_TOKEN", "theirs")
    assert refusal(Role.OWNER, "mine") is None and refusal(Role.BRIDGE, "theirs") is None
    assert refusal(Role.OWNER, "theirs").reason == "that's the BRIDGE_TOKEN; this needs the OWNER_TOKEN"
    assert refusal(Role.BRIDGE, "min").reason == "wrong or missing token"
    assert refusal(Role.BRIDGE, None).configured  # a token is set; nothing was presented
    assert refusal(Role.BRIDGE, 12345) is not None  # whatever isn't the token is refused, of any type
    monkeypatch.setenv("OWNER_TOKEN", "")
    assert not refusal(Role.OWNER, "").configured  # an empty token never matches an empty setting
    assert [profile.role for profile in (bridge_module.PROFILES["desktop"], bridge_module.PROFILES["web"], bridge_module.DEFAULT_PROFILE)] == [Role.OWNER, Role.OWNER, Role.BRIDGE]


# --- the handshake --------------------------------------------------------------------------------


def test_the_protocol_version_is_checked(client):
    assert refused(client, v=2, token="the-bridge-token", channel="discord") == (1008, "this agent speaks bridge protocol 1, not 2")
    assert refused(client, v="1", token="the-bridge-token", channel="discord")[0] == 1008
    # Version problems are only discussed with clients that are allowed in.
    assert refused(client, v=2, token="nope", channel="discord") == (1008, "wrong or missing token")

    with client.websocket_connect("/bridge/ws") as ws:  # leaving it out means version 1
        ws.send_text(json.dumps({"type": "start", "token": "the-bridge-token", "channel": "discord"}))
        assert ws.receive_json()["type"] == "ready"


def test_other_bad_starts_are_refused_with_a_reason(client):
    assert refused(client, token="the-bridge-token", channel="discord", sample_rate=12345)[1].startswith("sample_rate must be one of")
    assert refused(client, token="the-bridge-token", channel="discord", sample_rate="fast")[1].startswith("sample_rate must be one of")
    assert refused(client, token="the-owner-token", channel="desktop", tier="private")[1] == "tier must be public, contacts, or trusted"
    with client.websocket_connect("/bridge/ws") as ws:
        ws.send_text(json.dumps({"type": "hello"}))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert (closed.value.code, closed.value.reason) == (1008, "expected a start message")


# --- is this setup able to take calls? -------------------------------------------------------------


@pytest.fixture
def bare_env(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def texts(findings, level) -> str:
    return "\n".join(f.text for f in findings if f.level == level)


def test_setup_check_finds_what_would_break_a_call(settings, bare_env):
    found = checks.check_setup(settings)
    problems = texts(found, "problem")
    assert "DEEPGRAM_API_KEY isn't set" in problems and "CARTESIA_API_KEY isn't set" in problems
    assert "voice.tts.voice_id is empty" in problems
    warnings = texts(found, "warning")
    for expected in ("ANTHROPIC_API_KEY isn't set", "OWNER_TOKEN isn't set", "BRIDGE_TOKEN isn't set", "TWILIO_AUTH_TOKEN isn't set", "phone.public_base_url isn't set", "notify.webhook_url isn't set"):
        assert expected in warnings, expected

    for key in ("DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY", "TWILIO_AUTH_TOKEN"):
        bare_env.setenv(key, "set")
    bare_env.setenv("OWNER_TOKEN", "a-long-random-owner-token")
    bare_env.setenv("BRIDGE_TOKEN", "a-long-random-bridge-token")
    settings.voice.tts.voice_id = "voice-123"
    settings.phone.public_base_url = "https://agent.example.com"
    settings.notify.webhook_url = "https://ntfy.sh/my-topic"
    found = checks.check_setup(settings)
    assert not checks.problems(found) and not texts(found, "warning")

    settings.voice.tts.provider = "elevenlabs"  # the key that's needed follows the provider you chose
    assert "ELEVENLABS_API_KEY isn't set" in texts(checks.check_setup(settings), "problem")


def test_setup_check_on_tokens_and_the_rest(settings, bare_env):
    bare_env.setenv("OWNER_TOKEN", "same-token-for-both")
    bare_env.setenv("BRIDGE_TOKEN", "same-token-for-both")
    assert "OWNER_TOKEN and BRIDGE_TOKEN are the same" in texts(checks.check_setup(settings), "problem")
    bare_env.setenv("BRIDGE_TOKEN", "short")
    assert "BRIDGE_TOKEN is short" in texts(checks.check_setup(settings), "warning")

    settings.owner.timezone = "Mars/Olympus"
    settings.owner.name = "Your Name"
    settings.phone.validate_signature = False
    settings.phone.voicemail.enabled = False
    (settings.root / "me" / "about-me.md").unlink()
    found = checks.check_setup(settings)
    assert "isn't a time zone name" in texts(found, "problem")
    for expected in ("still the placeholder", "No context documents", "anyone who finds this server can pose as any caller", "just hung up on"):
        assert expected in texts(found, "warning"), expected

    only_voice = checks.check_setup(settings, areas=(checks.VOICE,))
    assert {f.area for f in only_voice} == {checks.VOICE}


def write_project(tmp_path, voice_id="voice-123") -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "me").mkdir()
    (tmp_path / "me" / "about-me.md").write_text(EXAMPLE.read_text())
    config = tmp_path / "config" / "agent.yaml"
    config.write_text(f"owner:\n  name: Alex Rivera\nvoice:\n  tts:\n    voice_id: '{voice_id}'\n")
    return config


def test_check_command_and_a_server_that_wont_start_broken(tmp_path, bare_env, capsys):
    import uvicorn

    started = []
    bare_env.setattr(uvicorn, "run", lambda app, **options: started.append(options))
    config = write_project(tmp_path)

    with pytest.raises(SystemExit) as stopped:
        main(["--config", str(config), "check"])
    out = capsys.readouterr().out
    assert stopped.value.code == 1 and "PROBLEM  DEEPGRAM_API_KEY isn't set" in out and "2 problems to fix" in out

    with pytest.raises(SystemExit) as stopped:  # better you find out now than a caller does
        main(["--config", str(config), "serve"])
    err = capsys.readouterr().err
    assert stopped.value.code == 2 and started == []
    assert "PROBLEM  DEEPGRAM_API_KEY isn't set" in err and "can't take calls yet" in err
    assert "is set (" not in err  # the things that are fine aren't listed at startup

    bare_env.setenv("DEEPGRAM_API_KEY", "set")
    bare_env.setenv("CARTESIA_API_KEY", "set")
    main(["--config", str(config), "check"])
    out = capsys.readouterr().out
    assert "Ready to take calls" in out and "warning  OWNER_TOKEN isn't set" in out and "PROBLEM" not in out

    main(["--config", str(config), "serve", "--port", "8123"])  # warnings don't stop it
    assert len(started) == 1 and started[0]["port"] == 8123
    assert "warning  OWNER_TOKEN isn't set" in capsys.readouterr().err

    bare_env.setenv("OWNER_TOKEN", "one-and-the-same-token")
    bare_env.setenv("BRIDGE_TOKEN", "one-and-the-same-token")
    with pytest.raises(SystemExit):
        main(["--config", str(config), "serve"])
    assert "are the same" in capsys.readouterr().err and len(started) == 1
