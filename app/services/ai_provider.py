"""AI provider adapter (Stage 15).

``get_provider()`` returns the configured provider:

* ``anthropic`` — Claude through the official Anthropic SDK (needs ``ANTHROPIC_API_KEY``). Calls carry an
  opaque per-organization user id in ``metadata.user_id`` (never names or e-mail addresses).
* ``none`` — no generated text; the assistant works in *passages* mode (search results only).
* ``fake`` — deterministic, offline, used by the test-suite. Never use in production.

Every provider returns a ``Completion`` or raises ``AIUnavailable`` with a message safe to show users.
"""
import re
from dataclasses import dataclass

from flask import current_app


class AIUnavailable(RuntimeError):
    pass


@dataclass
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    model: str
    provider: str
    stop_reason: str | None = None


class Provider:
    key = ""
    label = ""
    generates = True

    def complete(self, system: str, messages: list[dict], *, max_tokens: int, user_ref: str) -> Completion:
        raise NotImplementedError


class NoProvider(Provider):
    key = "none"
    label = "No AI provider configured"
    generates = False

    def complete(self, system, messages, *, max_tokens, user_ref):
        raise AIUnavailable("No AI provider is configured, so the assistant can only show matching passages.")


class AnthropicProvider(Provider):
    key = "anthropic"
    label = "Anthropic Claude"

    def __init__(self, api_key, model, timeout):
        self.api_key, self.model, self.timeout = api_key, model, timeout

    def complete(self, system, messages, *, max_tokens, user_ref):
        import anthropic
        if not self.api_key:
            raise AIUnavailable("The AI provider isn't set up: ANTHROPIC_API_KEY is missing.")
        client = anthropic.Anthropic(api_key=self.api_key, timeout=self.timeout, max_retries=2)
        try:
            msg = client.messages.create(model=self.model, max_tokens=max_tokens, system=system, messages=messages,
                                         metadata={"user_id": user_ref})
        except anthropic.AuthenticationError:
            current_app.logger.error("AI provider rejected the API key")
            raise AIUnavailable("The AI service rejected our credentials. Please tell your administrator.")
        except anthropic.RateLimitError:
            raise AIUnavailable("The AI service is busy right now. Try again in a minute.")
        except (anthropic.APITimeoutError, anthropic.APIConnectionError):
            raise AIUnavailable("Couldn't reach the AI service. Try again shortly.")
        except anthropic.APIStatusError as e:
            current_app.logger.warning("AI provider error %s", e.status_code)
            raise AIUnavailable("The AI service returned an error. Try again shortly.")
        text = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text").strip()
        if msg.stop_reason == "refusal" and not text:
            text = "I can't help with that request."
        return Completion(text=text, input_tokens=msg.usage.input_tokens or 0,
                          output_tokens=msg.usage.output_tokens or 0, model=msg.model, provider=self.key,
                          stop_reason=msg.stop_reason)


class FakeProvider(Provider):
    """Offline stand-in for tests: echoes the first cited source so citation handling can be checked."""
    key = "fake"
    label = "Test provider"

    def complete(self, system, messages, *, max_tokens, user_ref):
        if current_app.config.get("AI_FAKE_FAIL"):
            raise AIUnavailable("Couldn't reach the AI service. Try again shortly.")
        last = messages[-1]["content"]
        forced = current_app.config.get("AI_FAKE_RESPONSE")
        if forced:
            text = forced
        elif "<sources>" in last:
            text = self._answer(last)
        elif last.startswith("<document"):
            heads = re.findall(r"^\d+\.\s+([A-Z][^\n]{2,60})$", last, re.M)
            text = "This document covers:\n" + "\n".join(f"- {h}" for h in heads[:8]) if heads else \
                "This document sets out company rules."
        else:
            text = "DRAFT: " + last[-300:].strip()
        return Completion(text=text, input_tokens=(len(system) + sum(len(m["content"]) for m in messages)) // 4,
                          output_tokens=len(text) // 4, model="fake-model", provider=self.key, stop_reason="end_turn")


    @staticmethod
    def _answer(prompt):
        """Quote the source sentence that shares most words with the question, citing its number."""
        q = re.search(r"Question: (.*)$", prompt, re.S)
        words = set(re.findall(r"[a-z]{3,}", (q.group(1) if q else "").lower()))
        best, best_n, best_score = None, None, 0
        for m in re.finditer(r"^\[(\d+)\] [^\n]*\n(.*?)(?=^\[\d+\] |</sources>)", prompt, re.S | re.M):
            for sent in re.split(r"(?<=[.!?])\s+", m.group(2).replace("\n", " ")):
                score = len(words & set(re.findall(r"[a-z]{3,}", sent.lower())))
                if score > best_score:
                    best, best_n, best_score = sent.strip(), m.group(1), score
        if not best:
            return "I couldn't find that in the company documents I can see. Please ask HR."
        return f"According to the policy: {best} [{best_n}]"


def get_provider():
    cfg = current_app.config
    key = (cfg.get("AI_PROVIDER") or "none").lower()
    if key == "anthropic":
        import os
        return AnthropicProvider(os.environ.get("ANTHROPIC_API_KEY") or cfg.get("ANTHROPIC_API_KEY"),
                                 cfg.get("AI_MODEL", "claude-haiku-5-5"), cfg.get("AI_TIMEOUT_SECONDS", 30))
    if key == "fake":
        return FakeProvider()
    return NoProvider()
