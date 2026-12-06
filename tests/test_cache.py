import json
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest

from chilango_bench.config import get_settings
from chilango_bench.core.exceptions import RunnerError
from chilango_bench.runners.base import RunnerResponse
from chilango_bench.runners.cache import (
    CachedRunner,
    CacheIdentity,
    ResponseCache,
    normalize_base_url,
    request_key,
)
from chilango_bench.runners.factory import OllamaRunner
from chilango_bench.runners.mock import MockRunner
from chilango_bench.runners.openai import OpenAIRunner

IDENTITY = CacheIdentity(
    provider="ollama", model="qwen2.5:1.5b", base_url="http://localhost:11434/v1"
)
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


def cached(directory: Path, runner: MockRunner, identity: CacheIdentity = IDENTITY) -> CachedRunner:
    return CachedRunner(runner, ResponseCache(directory), identity)


def entries(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file())


def test_a_repeated_call_is_served_from_the_cache(tmp_path: Path) -> None:
    inner = MockRunner(default_response="C", simulated_latency=1.5)
    runner = cached(tmp_path, inner)

    first = runner.generate("¿Qué es un chilango?", system_prompt="Responde breve")
    second = runner.generate("¿Qué es un chilango?", system_prompt="Responde breve")

    assert inner.call_count == 1
    assert (first.cached, second.cached) == (False, True)
    assert second.text == "C"
    assert second.latency_seconds == 1.5
    assert (second.prompt_tokens, second.completion_tokens) == (15, 5)
    assert (runner.hits, runner.misses) == (1, 1)


def test_a_new_runner_on_the_same_folder_resumes_from_disk(tmp_path: Path) -> None:
    cached(tmp_path, MockRunner()).generate("hola")
    inner = MockRunner()

    response = cached(tmp_path, inner).generate("hola")

    assert response.cached
    assert inner.call_count == 0


def test_two_models_never_share_an_entry(tmp_path: Path) -> None:
    llama = MockRunner("llama3.2:3b", default_response="A")
    gemma = MockRunner("gemma3:1b", default_response="D")
    cached(tmp_path, llama, CacheIdentity("ollama", "llama3.2:3b")).generate("misma pregunta")

    answer = cached(tmp_path, gemma, CacheIdentity("ollama", "gemma3:1b")).generate(
        "misma pregunta"
    )

    assert (answer.text, answer.cached, gemma.call_count) == ("D", False, 1)
    assert len(entries(tmp_path)) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"identity": CacheIdentity("ollama", "qwen2.5:1.5b", IDENTITY.base_url, "sha256:new")},
        {"identity": CacheIdentity("openai", "qwen2.5:1.5b", IDENTITY.base_url)},
        {"identity": CacheIdentity("ollama", "qwen2.5:1.5b", "http://gpu-box:11434/v1")},
        {"prompt": "hola "},
        {"system_prompt": "Responde en inglés"},
        {"temperature": 0.7},
        {"max_tokens": 64},
    ],
)
def test_any_change_to_the_request_is_a_new_key(change: dict[str, object]) -> None:
    request: dict[str, object] = {
        "identity": IDENTITY,
        "prompt": "hola",
        "system_prompt": None,
        "temperature": 0.0,
        "max_tokens": 512,
    }

    assert request_key(**request) != request_key(**(request | change))  # type: ignore[arg-type]


def test_a_changed_prompt_or_setting_calls_the_model_again(tmp_path: Path) -> None:
    inner = MockRunner()
    runner = cached(tmp_path, inner)
    runner.generate("hola", temperature=0.0)

    runner.generate("hola", temperature=0.2)
    runner.generate("hola", temperature=0.0, max_tokens=8)
    runner.generate("hola, ¿qué tal?", temperature=0.0)

    assert inner.call_count == 4


@pytest.mark.parametrize(
    ("url", "normalized"),
    [
        ("http://user:hunter2@LocalHost:11434/v1/?api_key=sk-x#top", "http://localhost:11434/v1"),
        ("HTTPS://api.openai.com/v1/", "https://api.openai.com/v1"),
        (None, ""),
    ],
)
def test_base_url_is_normalized_without_credentials(url: str | None, normalized: str) -> None:
    assert normalize_base_url(url) == normalized


def test_credentials_never_reach_the_cache(tmp_path: Path) -> None:
    secret_key = "sk-very-secret-0123456789"
    url = "http://bench:hunter2@model.test/v1?token=tok-777"
    body = {"id": "x", "choices": [{"message": {"content": "B"}}]}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    client = httpx.Client(base_url="http://model.test/v1", transport=transport)
    inner = OpenAIRunner("m", api_key=secret_key, base_url=url, max_retries=0, client=client)
    identity = CacheIdentity("openai", "m", normalize_base_url(inner.base_url))

    CachedRunner(inner, ResponseCache(tmp_path), identity).generate("hola")

    (entry,) = entries(tmp_path)
    stored = entry.read_text(encoding="utf-8")
    for secret in (secret_key, "hunter2", "tok-777", "bench:"):
        assert secret not in stored
        assert secret not in entry.as_posix()


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text[: len(text) // 2],
        lambda text: "",
        lambda text: "not json",
        lambda text: "[]",
        lambda text: text.replace('"format": 1', '"format": 99'),
        lambda text: text.replace('"prompt": "hola"', '"prompt": "otra"'),
        lambda text: text.replace('"text": "B"', '"text": 7'),
        lambda text: text.replace('"latency_seconds": 0.005', '"latency_seconds": "fast"'),
        lambda text: text.replace('"prompt_tokens": 15', '"prompt_tokens": true'),
    ],
)
def test_a_damaged_entry_is_ignored_and_recomputed(tmp_path: Path, damage: object) -> None:
    cached(tmp_path, MockRunner()).generate("hola")
    (entry,) = entries(tmp_path)
    entry.write_text(damage(entry.read_text(encoding="utf-8")), encoding="utf-8")  # type: ignore[operator]
    inner = MockRunner()

    response = cached(tmp_path, inner).generate("hola")

    assert (response.text, response.cached, inner.call_count) == ("B", False, 1)
    assert cached(tmp_path, MockRunner()).generate("hola").cached


def test_an_entry_stored_under_another_key_is_not_trusted(tmp_path: Path) -> None:
    cached(tmp_path, MockRunner(default_response="A")).generate("pregunta uno")
    cached(tmp_path, MockRunner(default_response="D")).generate("pregunta dos")
    first, second = entries(tmp_path)
    first.write_bytes(second.read_bytes())

    inner = MockRunner(default_response="A")
    runner = cached(tmp_path, inner)

    assert runner.generate("pregunta uno").text == "A"
    assert runner.generate("pregunta dos").text == "D"
    assert inner.call_count == 1


def test_failed_calls_are_not_cached(tmp_path: Path) -> None:
    failing = cached(tmp_path, MockRunner(should_raise=RunnerError("server down")))

    with pytest.raises(RunnerError):
        failing.generate("hola")

    assert entries(tmp_path) == []
    inner = MockRunner()
    assert not cached(tmp_path, inner).generate("hola").cached
    assert inner.call_count == 1


def test_an_unwritable_cache_does_not_stop_the_run(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    runner = cached(blocker / "cache", MockRunner())

    assert runner.generate("hola").text == "B"
    assert runner.generate("hola").text == "B"
    assert runner.write_failures == 2
    assert runner.first_write_error is not None


@POSIX
def test_cache_files_are_private(tmp_path: Path) -> None:
    directory = tmp_path / "cache"
    cached(directory, MockRunner()).generate("hola")

    (entry,) = entries(directory)
    assert stat.S_IMODE(entry.stat().st_mode) == 0o600
    for folder in (directory, entry.parent):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert not list(directory.rglob("*.tmp"))


def test_entries_record_the_request_without_secrets(tmp_path: Path) -> None:
    cached(tmp_path, MockRunner()).generate("hola", system_prompt="sé breve")

    (entry,) = entries(tmp_path)
    data = json.loads(entry.read_text(encoding="utf-8"))
    assert data["format"] == 1
    assert data["key"] == entry.stem
    assert data["request"]["model"] == "qwen2.5:1.5b"
    assert data["request"]["system_prompt"] == "sé breve"
    assert set(data["response"]) >= {"text", "latency_seconds"}


def tags_runner(handler: object, model: str = "qwen2.5:1.5b") -> OllamaRunner:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.Client(base_url="http://localhost:11434/v1", transport=transport)
    return OllamaRunner(model, base_url="http://localhost:11434/v1", client=client)


TAGS = {
    "models": [
        {"name": "qwen2.5:1.5b", "model": "qwen2.5:1.5b", "digest": "65ec06548149"},
        {"name": "llama3:latest", "model": "llama3:latest", "digest": "365c0bd3c000"},
    ]
}


@pytest.mark.parametrize(
    ("model", "digest"),
    [("qwen2.5:1.5b", "65ec06548149"), ("llama3", "365c0bd3c000"), ("gemma3:1b", "")],
)
def test_ollama_digest_comes_from_the_tags_endpoint(model: str, digest: str) -> None:
    seen: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=TAGS)

    assert tags_runner(reply, model).model_digest() == digest
    assert seen == ["http://localhost:11434/api/tags"]


@pytest.mark.parametrize(
    "reply",
    [
        lambda _: httpx.Response(404, text="not found"),
        lambda _: httpx.Response(200, text="<html>"),
        lambda _: httpx.Response(200, json={"models": "x"}),
        lambda _: httpx.Response(200, json={"models": [{"name": "qwen2.5:1.5b", "digest": 5}]}),
    ],
)
def test_ollama_digest_is_empty_when_it_cannot_be_read(reply: object) -> None:
    assert tags_runner(reply).model_digest() == ""


def test_ollama_digest_is_empty_when_the_server_is_down() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert tags_runner(refuse).model_digest() == ""


def test_other_runners_have_no_digest() -> None:
    assert MockRunner().model_digest() == ""


def test_cache_dir_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CHILANGO_CACHE_DIR", str(tmp_path / "explicit"))
    assert get_settings().cache_dir == tmp_path / "explicit"

    monkeypatch.delenv("CHILANGO_CACHE_DIR")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert get_settings().cache_dir == tmp_path / "xdg" / "chilango-bench"

    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    assert get_settings().cache_dir == tmp_path / "home" / ".cache" / "chilango-bench"


def test_response_cache_round_trip_keeps_every_field(tmp_path: Path) -> None:
    cache = ResponseCache(tmp_path)
    key, material = request_key(IDENTITY, "hola", None, 0.0, 512)
    response = RunnerResponse("A", 3, 1, 0.25, "qwen2.5:1.5b", {"id": "r1", "model": "qwen"})

    assert cache.put(key, material, response) is None
    restored = cache.get(key, material)

    assert restored == RunnerResponse(
        "A", 3, 1, 0.25, "qwen2.5:1.5b", {"id": "r1", "model": "qwen"}, cached=True
    )
    assert os.listdir(tmp_path)
