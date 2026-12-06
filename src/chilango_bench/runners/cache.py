"""Content-addressed cache of model answers, so an interrupted run resumes without repeating calls.

The key is a SHA-256 of everything that should change the answer: provider, endpoint (without
credentials), model, model digest when the runner can report one, system prompt, prompt,
temperature and max tokens. API keys and tokens are never part of the key or of an entry.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from chilango_bench.runners.base import BaseRunner, RunnerResponse

CACHE_FORMAT = 1
"""Bump when the key material or the entry layout changes; entries of other formats are misses."""
MAX_ENTRY_BYTES = 4 * 1024 * 1024
_RESPONSE_FIELDS: dict[str, type | tuple[type, ...]] = {
    "text": str,
    "prompt_tokens": int,
    "completion_tokens": int,
    "latency_seconds": (int, float),
    "model_name": str,
    "raw_response": dict,
}


@dataclass(frozen=True)
class CacheIdentity:
    """Which model answers: never shared between providers, endpoints, models or digests."""

    provider: str
    model: str
    base_url: str = ""
    model_digest: str = ""


def normalize_base_url(url: str | None) -> str:
    """Scheme, host, port and path only: user, password, query and fragment are dropped."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), "", ""))


def request_key(
    identity: CacheIdentity,
    prompt: str,
    system_prompt: str | None,
    temperature: float,
    max_tokens: int,
) -> tuple[str, dict[str, object]]:
    """The cache key and the request it was computed from."""
    material: dict[str, object] = {
        "format": CACHE_FORMAT,
        **asdict(identity),
        "system_prompt": system_prompt,
        "prompt": prompt,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    canonical = json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), material


class ResponseCache:
    """One JSON file per key under `<dir>/<first two hex digits>/`, readable only by its owner."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def get(self, key: str, material: dict[str, object]) -> RunnerResponse | None:
        """The stored answer, or None when it is missing, damaged or for another request."""
        path = self._path(key)
        try:
            if path.stat().st_size > MAX_ENTRY_BYTES:
                return None
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        return _parse_entry(entry, key, material)

    def put(self, key: str, material: dict[str, object], response: RunnerResponse) -> str | None:
        """Write the entry atomically; returns the error instead of raising when it cannot."""
        answer = asdict(response)
        del answer["cached"]
        text = json.dumps(
            {"format": CACHE_FORMAT, "key": key, "request": material, "response": answer},
            ensure_ascii=False,
            indent=1,
        )
        path = self._path(key)
        try:
            for folder in (self.directory, path.parent):
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_atomically(path, text)
        except OSError as exc:
            return f"{exc.strerror or exc} ({exc.filename or path})"
        return None

    def _path(self, key: str) -> Path:
        return self.directory / key[:2] / f"{key}.json"


def _write_atomically(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _parse_entry(entry: object, key: str, material: dict[str, object]) -> RunnerResponse | None:
    if not isinstance(entry, dict) or entry.get("format") != CACHE_FORMAT:
        return None
    if entry.get("key") != key or entry.get("request") != material:
        return None
    answer = entry.get("response")
    if not isinstance(answer, dict) or set(answer) != set(_RESPONSE_FIELDS):
        return None
    for name, kind in _RESPONSE_FIELDS.items():
        if not isinstance(answer[name], kind) or isinstance(answer[name], bool):
            return None
    return RunnerResponse(**answer, cached=True)


class CachedRunner(BaseRunner):
    """Answers from the cache when it can, otherwise asks `runner` and stores the answer.

    Only successful answers are stored, so a failed call is retried on the next run.
    """

    def __init__(self, runner: BaseRunner, cache: ResponseCache, identity: CacheIdentity) -> None:
        super().__init__(runner.model_name)
        self.runner = runner
        self.cache = cache
        self.identity = identity
        self.hits = 0
        self.misses = 0
        self.write_failures = 0
        self.first_write_error: str | None = None
        self._lock = threading.Lock()

    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> RunnerResponse:
        key, material = request_key(self.identity, prompt, system_prompt, temperature, max_tokens)
        stored = self.cache.get(key, material)
        if stored is not None:
            with self._lock:
                self.hits += 1
            return stored
        response = self.runner.generate(prompt, system_prompt, temperature, max_tokens)
        error = self.cache.put(key, material, response)
        with self._lock:
            self.misses += 1
            if error is not None:
                self.write_failures += 1
                self.first_write_error = self.first_write_error or error
        return replace(response, cached=False)

    def model_digest(self) -> str:
        return self.runner.model_digest()
