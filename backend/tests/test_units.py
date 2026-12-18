from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from jarvis.audit import AuditLog
from jarvis.brain.claude import history_content
from jarvis.brain.provider import Usage
from jarvis.config import ModelPrice, Settings
from jarvis.cost import CostTracker, response_cost
from jarvis.redact import redact
from jarvis.security import bearer_token, origin_allowed, token_matches
from jarvis.sessions import trim_history

# ---- config ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "example.com"])  # noqa: S104
def test_config_refuses_non_loopback_host(host: str) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        Settings(host=host)


def test_config_refuses_non_loopback_host_from_env(monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_HOST", "0.0.0.0")  # noqa: S104
    with pytest.raises(ValidationError, match="loopback"):
        Settings()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "127.0.0.2"])
def test_config_accepts_loopback(host: str) -> None:
    assert Settings(host=host).host == host


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:11434",
        "http://192.168.1.20:11434",
        "http://ollama.example.com:11434",
        "ftp://127.0.0.1:11434",
        "127.0.0.1:11434",
    ],
)
def test_config_refuses_non_loopback_llm_base_url(url: str) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        Settings(llm={"base_url": url})


def test_config_refuses_non_loopback_llm_base_url_from_env(monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_LLM__BASE_URL", "http://10.0.0.5:11434")
    with pytest.raises(ValidationError, match="loopback"):
        Settings()


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434/"]
)
def test_config_accepts_loopback_llm_base_url(url: str) -> None:
    assert Settings(llm={"base_url": url}).llm.base_url == url.rstrip("/")


def test_config_rejects_unknown_provider() -> None:
    with pytest.raises(ValidationError):
        Settings(llm={"provider": "openai"})


def test_config_loads_toml_defaults() -> None:
    s = Settings()
    assert s.port == 8765
    assert s.llm.provider == "ollama"
    assert s.llm.model == "qwen3:8b"
    assert s.llm.base_url == "http://127.0.0.1:11434"
    assert s.llm.think is False and s.llm.num_ctx == 8192 and s.llm.keep_alive == "10m"
    assert s.llm.paid is False
    assert s.daily_spend_cap_usd == 5.0
    assert s.prices["claude-opus-5-5"].input == 4.0
    prompt = s.load_system_prompt()
    assert "JARVIS" in prompt and "small local model" in prompt
    assert "Never claim an action happened" in prompt and "<untrusted_content>" in prompt
    assert s.voice.tts.speed == 1.15


def test_local_toml_overrides_base(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "jarvis.toml").write_text('port = 9000\nmodel = "claude-opus-5-5"\n')
    (tmp_path / "jarvis.local.toml").write_text("port = 9001\n")
    monkeypatch.setenv("JARVIS_CONFIG_DIR", str(tmp_path))
    assert Settings().port == 9001
    monkeypatch.setenv("JARVIS_PORT", "9002")
    assert Settings().port == 9002


def test_local_toml_overrides_one_llm_field_and_keeps_the_rest(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "jarvis.toml").write_text('[llm]\nmodel = "qwen3:8b"\nnum_ctx = 4096\n')
    (tmp_path / "jarvis.local.toml").write_text('[llm]\nmodel = "does-not-exist"\n')
    monkeypatch.setenv("JARVIS_CONFIG_DIR", str(tmp_path))
    s = Settings()
    assert s.llm.model == "does-not-exist"
    assert s.llm.num_ctx == 4096  # deep-merged, not replaced


# ---- security -------------------------------------------------------------------------


def test_token_matching() -> None:
    assert token_matches("abc", "abc")
    assert not token_matches("abc", "abd")
    assert not token_matches("abc", "")
    assert not token_matches("abc", None)
    assert bearer_token("Bearer abc") == "abc"
    assert bearer_token("Basic abc") is None
    assert bearer_token(None) is None


def test_origin_allowlist() -> None:
    allowed = ["http://localhost:5173", "http://127.0.0.1:5173"]
    assert origin_allowed("http://127.0.0.1:5173", allowed)
    assert not origin_allowed("http://evil.example", allowed)
    assert not origin_allowed("http://localhost:5174", allowed)
    assert not origin_allowed(None, allowed)
    assert not origin_allowed("null", allowed)


# ---- cost -----------------------------------------------------------------------------


def test_cost_math() -> None:
    prices = {"claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_read=0.20)}
    u = Usage(
        input_tokens=3000,
        output_tokens=500,
        cache_read_input_tokens=10_000,
        cache_creation_input_tokens=1000,
    )
    usd, est = response_cost(u, "claude-opus-5-5", prices, "claude-opus-5-5")
    # 3000*4 + 500*20 + 10000*0.2 + 1000*5.0 = 12000+10000+2000+5000 = 29000 / 1e6
    assert usd == pytest.approx(0.029)
    assert est is False


def test_cost_unknown_model_is_estimated() -> None:
    prices = {"claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_read=0.20)}
    usd, est = response_cost(Usage(input_tokens=1_000_000), "mystery", prices, "claude-opus-5-5")
    assert usd == pytest.approx(4.0)
    assert est is True


def test_cost_sums_fallback_iterations_at_each_models_price() -> None:
    prices = {
        "claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_read=0.2),
        "claude-opus-4-8": ModelPrice(input=5.0, output=25.0, cache_read=0.5),
    }
    u = Usage(
        input_tokens=1,
        output_tokens=1,
        iterations=(
            ("claude-opus-5-5", Usage(input_tokens=1_000_000)),
            ("claude-opus-4-8", Usage(output_tokens=1_000_000)),
        ),
    )
    usd, _ = response_cost(u, "claude-opus-4-8", prices, "claude-opus-5-5")
    assert usd == pytest.approx(4.0 + 25.0)


def test_cost_tracker_cap_and_day_rollover() -> None:
    day = [dt.date(2026, 12, 17)]
    t = CostTracker(1.0, today=lambda: day[0])
    t.add(0.6)
    assert not t.over_cap()
    t.add(0.5)
    assert t.over_cap()
    day[0] = dt.date(2026, 12, 18)
    assert t.today_usd == 0.0
    assert not t.over_cap()


def test_cost_tracker_restores_from_audit(tmp_path: Path) -> None:
    a = AuditLog(tmp_path)
    a.write("chat.done", session_id="s", cost_usd=0.25)
    a.write("chat.request", session_id="s")
    a.write("chat.done", session_id="s", cost_usd=0.5)
    t = CostTracker(5.0)
    t.load_from_audit(tmp_path)
    assert t.today_usd == pytest.approx(0.75)


# ---- audit + redaction ----------------------------------------------------------------


def test_redact_patterns() -> None:
    s = (
        "key sk-ant-api03-AbC_d-123 and Bearer abc.def-ghi and /ws?token=xyz123&a=1 "
        "and sk-testABCDEFGHIJKLMNOP123 and ghp_abcdef123456"
    )
    out = redact(s)
    assert "AbC_d-123" not in out
    assert "abc.def-ghi" not in out
    assert "xyz123" not in out
    assert "sk-testABCDEFGHIJKLMNOP123" not in out
    assert "ghp_abcdef123456" not in out
    assert "sk-ant-[REDACTED]" in out and "sk-[REDACTED]" in out


def test_audit_has_no_content_by_default_and_redacts(tmp_path: Path) -> None:
    a = AuditLog(tmp_path)
    a.write("chat.request", session_id="s1", model="m", content="secret plans")
    a.write("chat.error", session_id="s1", code="x", note="leaked sk-ant-test-123456789")
    a.write("chat.error", session_id="s1", code="y", note="leaked sk-test1234567890abcdef")
    text = next(tmp_path.glob("audit-*.jsonl")).read_text(encoding="utf-8")
    assert "secret plans" not in text
    assert "sk-ant-test-123456789" not in text
    assert "sk-test1234567890abcdef" not in text
    assert "sk-ant-[REDACTED]" in text
    recs = [json.loads(line) for line in text.splitlines()]
    assert [r["event"] for r in recs] == ["chat.request", "chat.error", "chat.error"]
    assert all("ts" in r for r in recs)


def test_audit_logs_content_only_when_enabled(tmp_path: Path) -> None:
    a = AuditLog(tmp_path, log_content=True)
    a.write("chat.request", session_id="s1", content="hello sk-ant-test-abc")
    text = next(tmp_path.glob("audit-*.jsonl")).read_text(encoding="utf-8")
    assert "hello" in text
    assert "sk-ant-test-abc" not in text


# ---- history trimming -----------------------------------------------------------------


def _alternates(msgs: list[dict]) -> bool:
    return all(m["role"] == ("user" if i % 2 == 0 else "assistant") for i, m in enumerate(msgs))


@pytest.mark.parametrize("max_messages", [2, 3, 4, 5, 10])
def test_trim_history_keeps_valid_alternation(max_messages: int) -> None:
    msgs = []
    for i in range(12):
        msgs.append({"role": "user", "content": f"u{i}"})
        msgs.append({"role": "assistant", "content": f"a{i}"})
    out = trim_history(msgs, max_messages)
    assert len(out) <= max_messages
    assert out and out[0]["role"] == "user"
    assert _alternates(out)
    assert out[-1]["content"] == "a11"  # newest kept


def test_trim_history_handles_trailing_user_and_duplicates() -> None:
    msgs = [
        {"role": "assistant", "content": "orphan"},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
    ]
    out = trim_history(msgs, 10)
    assert out[0]["role"] == "user"
    assert _alternates(out)
    assert out[-1]["content"] == "u3"


# ---- provider helpers -----------------------------------------------------------------


def test_history_content_drops_thinking_before_fallback() -> None:
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "s1"},
        {"type": "text", "text": "partial"},
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        {"type": "thinking", "thinking": "", "signature": "s2"},
        {"type": "text", "text": "rest"},
    ]
    out = history_content(blocks)
    assert [b["type"] for b in out] == ["text", "fallback", "thinking", "text"]
    assert history_content(blocks[3:]) == blocks[3:]
