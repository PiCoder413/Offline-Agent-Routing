"""Pluggable tiny-LLM query parser with GBNF constraint, validation, and rule fallback.

Design goals for phone-realistic deployment (FunctionGemma 270M, Qwen2.5-0.5B-Instruct,
Qwen3-0.6B non-thinking):
- Rule-first hot path (0 ms): common utterances never wake the LLM.
- Tiny constrained output (<= 80 tokens) using :func:`tool_schema.query_gbnf`.
- Strict validation: unknown ops, unknown fields, out-of-range numbers, and
  forbidden planner fields (``detour_min``, ``eta``, ``apply``, ...) are rejected.
- Safe fallback: any backend error, timeout, invalid JSON, or schema violation
  falls back to the deterministic :func:`parser.parse` (unless ``mode="llm_only"``).
- Zero mandatory extra dependencies: ``llama-cpp-python`` / ``llama-server`` are
  optional and imported/called lazily.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .models import Query
from .parser import parse as rule_parse
from .tool_schema import (
    ALLOWED_CATEGORIES,
    ALLOWED_OPS,
    extract_json_object,
    mcp_tool_definitions,
    query_gbnf,
    validate_query_payload,
)

DEFAULT_MAX_TOKENS = 80
DEFAULT_TEMPERATURE = 0.0


@dataclass
class LLMOutput:
    """Raw result returned by an :class:`LLMBackend`."""

    text: str
    tokens_out: int | None = None
    latency_ms: float = 0.0
    error: str | None = None


class LLMBackend(Protocol):
    """Minimal pluggable interface for local or test LLM runners."""

    name: str

    def generate(
        self,
        system_prompt: str,
        user_text: str,
        *,
        grammar: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> LLMOutput: ...


def build_system_prompt(*, no_think: bool = False) -> str:
    """Compact system prompt (< ~280 tokens) for constrained Query JSON emission."""
    ops = ", ".join(ALLOWED_OPS)
    cats = ", ".join(ALLOWED_CATEGORIES)
    prefix = "/no_think\n" if no_think else ""
    return (
        f"{prefix}Convert one road-trip driver utterance into a single JSON Query object. "
        "Output JSON only; never invent routes, ETAs, or detours.\n"
        f"ops: {ops}\n"
        f"categories: {cats}, null\n"
        "Use arrive_by_min as minutes since midnight (14:00 = 840). "
        "Hard vegetarian -> require_vegetarian:true; soft preference -> prefer_vegetarian:true. "
        "If unclear, output {\"op\":\"clarify\",\"clarify_reason\":\"...\"}.\n"
        "Examples:\n"
        'U: "gas in 20 minutes" -> {"op":"find_stop","category":"fuel","lookahead_min":20}\n'
        'U: "eat then gas" -> {"op":"find_sequence","steps":[{"op":"find_stop","category":"food"},{"op":"find_stop","category":"fuel"}]}\n'
        'U: "skip next stop" -> {"op":"remove_stop"}\n'
        'U: "remember max 8 min detour" -> {"op":"set_preference","preferences":{"default_max_detour_min":8}}'
    )


def build_functiongemma_prompt(user_text: str) -> str:
    """Format one turn using FunctionGemma's developer/tool-declaration structure.

    FunctionGemma 270M requires a developer message declaring available tools so
    it emits a function call rather than plain text.
    """
    tool_json = json.dumps(mcp_tool_definitions()[0], separators=(",", ":"))
    return (
        "<start_of_turn>developer\n"
        "You are a model that can do function calling with the following functions.\n"
        f"{tool_json}\n"
        "<end_of_turn>\n"
        "<start_of_turn>user\n"
        f"{user_text}\n"
        "<end_of_turn>\n"
        "<start_of_turn>model\n"
    )


class LlamaCppPythonBackend:
    """Optional in-process adapter around ``llama-cpp-python`` (not installed by default)."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        name: str | None = None,
        n_ctx: int = 1024,
        n_threads: int = 4,
    ):
        self.model_path = Path(model_path)
        self.name = name or f"llama-cpp:{self.model_path.name}"
        self.n_ctx = n_ctx
        self.n_threads = n_threads
        self._llm = None

    def _ensure_loaded(self) -> None:
        if self._llm is not None:
            return
        try:
            from llama_cpp import Llama  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "llama-cpp-python is not installed. Install it separately when running "
                "real GGUF models, or use LlamaServerBackend / a fake backend."
            ) from exc
        if not self.model_path.exists():
            raise RuntimeError(f"GGUF model not found: {self.model_path}")
        self._llm = Llama(
            model_path=str(self.model_path),
            n_ctx=self.n_ctx,
            n_threads=self.n_threads,
            verbose=False,
        )

    def generate(
        self,
        system_prompt: str,
        user_text: str,
        *,
        grammar: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> LLMOutput:
        t0 = time.perf_counter()
        try:
            self._ensure_loaded()
            kwargs: dict = {
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if grammar:
                from llama_cpp import LlamaGrammar  # type: ignore[import-not-found]
                kwargs["grammar"] = LlamaGrammar.from_string(grammar)
            resp = self._llm.create_chat_completion(**kwargs)
            content = resp["choices"][0]["message"]["content"] or ""
            tokens = resp.get("usage", {}).get("completion_tokens")
            return LLMOutput(
                text=content,
                tokens_out=int(tokens) if tokens is not None else None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            return LLMOutput(
                text="",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=str(exc),
            )


class LlamaServerBackend:
    """Optional HTTP adapter for a local ``llama-server`` (e.g. http://127.0.0.1:8080)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        *,
        name: str = "llama-server",
        timeout_s: float = 15.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.name = name
        self.timeout_s = timeout_s

    def generate(
        self,
        system_prompt: str,
        user_text: str,
        *,
        grammar: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> LLMOutput:
        t0 = time.perf_counter()
        payload: dict = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_text},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if grammar:
            payload["grammar"] = grammar
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"] or ""
            tokens = body.get("usage", {}).get("completion_tokens")
            return LLMOutput(
                text=content,
                tokens_out=int(tokens) if tokens is not None else None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            return LLMOutput(
                text="",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=str(exc),
            )


@dataclass
class HybridParseResult:
    """Outcome of parsing one utterance through the rule/LLM pipeline."""

    query: Query
    source: str                                     # "rule" | "llm" | "rule_fallback" | "llm_error"
    llm_latency_ms: float = 0.0
    llm_tokens_out: int | None = None
    validation_errors: list[str] = field(default_factory=list)
    raw_llm_output: str | None = None
    used_fallback: bool = False


class LLMQueryParser:
    """Orchestrates rule-first / LLM-first parsing with strict validation & fallback.

    Modes:
    - ``"rule_first"`` (default): run zero-LLM ``parse()`` first; call the LLM only
      when the rule parser returns ``op="clarify"``. Lowest phone latency.
    - ``"llm_first"``: always call the LLM, falling back to ``parse()`` on failure.
    - ``"llm_only"``: always call the LLM; on failure return ``op="clarify"`` with
      validation errors (used for strict model benchmarking).
    """

    def __init__(
        self,
        backend: LLMBackend,
        *,
        mode: str = "rule_first",
        use_grammar: bool = True,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        no_think: bool = False,
    ):
        if mode not in ("rule_first", "llm_first", "llm_only"):
            raise ValueError(f"unsupported mode: {mode}")
        self.backend = backend
        self.mode = mode
        self.use_grammar = use_grammar
        self.max_tokens = max_tokens
        self.no_think = no_think
        self.system_prompt = build_system_prompt(no_think=no_think)
        self._grammar = query_gbnf() if use_grammar else None

    def parse(self, text: str) -> HybridParseResult:
        if self.mode == "rule_first":
            r = rule_parse(text)
            if r.op != "clarify":
                return HybridParseResult(query=r, source="rule")

        # Qwen3's chat template only honors /no_think reliably in the user turn;
        # a system-only marker leaves thinking mode on when grammar is disabled.
        user_text = f"{text} /no_think" if self.no_think else text
        out = self.backend.generate(
            self.system_prompt,
            user_text,
            grammar=self._grammar,
            max_tokens=self.max_tokens,
            temperature=DEFAULT_TEMPERATURE,
        )
        errors: list[str] = []
        if out.error:
            errors.append(f"backend_error:{out.error}")
            query = None
        else:
            obj, extract_err = extract_json_object(out.text)
            if extract_err or obj is None:
                errors.append(extract_err or "extract_failed")
                query = None
            else:
                query, errors = validate_query_payload(obj, raw_text=text)

        if query is not None and not errors:
            return HybridParseResult(
                query=query,
                source="llm",
                llm_latency_ms=out.latency_ms,
                llm_tokens_out=out.tokens_out,
                raw_llm_output=out.text,
            )

        if self.mode == "llm_only":
            return HybridParseResult(
                query=Query(
                    op="clarify",
                    raw_text=text,
                    clarify_reason="Could not safely parse request.",
                ),
                source="llm_error",
                llm_latency_ms=out.latency_ms,
                llm_tokens_out=out.tokens_out,
                validation_errors=errors,
                raw_llm_output=out.text,
                used_fallback=False,
            )

        fallback_q = rule_parse(text)
        return HybridParseResult(
            query=fallback_q,
            source="rule_fallback",
            llm_latency_ms=out.latency_ms,
            llm_tokens_out=out.tokens_out,
            validation_errors=errors,
            raw_llm_output=out.text,
            used_fallback=True,
        )
