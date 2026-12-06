"""Runner for a local Ollama server through its OpenAI-compatible API."""

import httpx

from chilango_bench.runners.openai import OpenAIRunner

DIGEST_TIMEOUT_SECONDS = 5.0


class OllamaRunner(OpenAIRunner):
    """OpenAI-compatible runner that can also read the model's digest from Ollama's own API."""

    def model_digest(self) -> str:
        """Digest of the local model from `GET /api/tags`, or "" when it cannot be read."""
        root = self.base_url.removesuffix("/v1")
        try:
            response = self._client.get(f"{root}/api/tags", timeout=DIGEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            models = response.json()["models"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return ""
        names = {self.model_name} if ":" in self.model_name else {f"{self.model_name}:latest"}
        for entry in models if isinstance(models, list) else []:
            if not isinstance(entry, dict):
                continue
            digest = entry.get("digest")
            if {entry.get("name"), entry.get("model")} & names and isinstance(digest, str):
                return digest
        return ""
