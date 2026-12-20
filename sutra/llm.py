"""Talks to the local model server. Uses only the Python standard library.

provider = ollama : Ollama's own API  (POST {base_url}/api/chat)
provider = openai : any OpenAI-compatible server (POST {base_url}/v1/chat/completions)
                    e.g. LM Studio, vLLM, llama.cpp server, Ollama's /v1, LocalAI.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass
class LLMConfig:
    provider: str = "ollama"          # ollama | openai
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5-coder:7b"
    api_key: str = ""
    temperature: float = 0.0
    timeout_seconds: int = 180
    disable_thinking: bool = True
    max_tokens: int = 1024


class LLMError(RuntimeError):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class LLMClient:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self.api_key = cfg.api_key or ""

    # ------------------------------------------------------------------ public
    def chat(self, messages: list[dict]) -> str:
        if self.cfg.provider == "ollama":
            text = self._ollama(messages)
        else:
            text = self._openai(messages)
        return _THINK.sub("", text).strip()

    def ping(self) -> str:
        """Short round trip to check the model answers."""
        return self.chat([{"role": "user", "content": "Reply with the single word: ready"}])

    def list_models(self) -> list[str]:
        """Model names the server offers (for the portal's drop-down)."""
        base = self.cfg.base_url.rstrip("/")
        if self.cfg.provider == "ollama":
            out = self._get(base + "/api/tags")
            return sorted(m.get("name", "") for m in out.get("models", []) if m.get("name"))
        url = base + ("/models" if base.endswith("/v1") else "/v1/models")
        out = self._get(url)
        return sorted(m.get("id", "") for m in out.get("data", []) if m.get("id"))

    # ---------------------------------------------------------------- private
    def _get(self, url: str) -> dict:
        return self._request(urllib.request.Request(url, headers=self._headers(), method="GET"), url)

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, url: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(), method="POST")
        return self._request(req, url)

    def _request(self, req, url: str) -> dict:
        # Local server: never route through a system proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.cfg.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            raise LLMError(f"Model server returned HTTP {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise LLMError(
                f"Cannot reach the model server at {url}: {e.reason}. "
                "Is Ollama / your model server running?"
            ) from e
        except TimeoutError as e:
            raise LLMError(f"Model server did not answer within {self.cfg.timeout_seconds}s") from e
        except json.JSONDecodeError as e:
            raise LLMError("Model server sent a reply that is not JSON") from e

    def _ollama(self, messages: list[dict]) -> str:
        url = self.cfg.base_url.rstrip("/") + "/api/chat"
        payload = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": self.cfg.temperature, "num_predict": self.cfg.max_tokens},
        }
        if self.cfg.disable_thinking:
            payload["think"] = False
        try:
            out = self._post(url, payload)
        except LLMError as e:
            # Older Ollama versions or non-thinking models may reject "think".
            if "think" in payload and "think" in str(e).lower():
                payload.pop("think")
                out = self._post(url, payload)
            else:
                raise
        try:
            return out["message"]["content"]
        except (KeyError, TypeError) as e:
            raise LLMError(f"Unexpected reply from Ollama: {str(out)[:300]}") from e

    def _openai(self, messages: list[dict]) -> str:
        base = self.cfg.base_url.rstrip("/")
        url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
        msgs = messages
        if self.cfg.disable_thinking and "qwen3" in self.cfg.model.lower():
            # Qwen3 soft switch to skip the long thinking step.
            msgs = [dict(m) for m in messages]
            msgs[-1]["content"] = msgs[-1]["content"] + "\n/no_think"
        payload = {
            "model": self.cfg.model,
            "messages": msgs,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
            "stream": False,
        }
        out = self._post(url, payload)
        try:
            return out["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"Unexpected reply from model server: {str(out)[:300]}") from e
