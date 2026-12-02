from __future__ import annotations

import json
import os
import socket
import tempfile
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from provider import BudgetExceeded, ProviderError, RateLimited, SAFETY_MARGIN, TransportTimeout, _number, _tokens

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"
ANTHROPIC_COMPACT_BETA = "compact-2026-09-04"

OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
OPENAI_COMPACT_URL = "https://api.openai.com/v1/responses/compact"

THROTTLE_BACKOFF = 15.0
THROTTLE_BACKOFF_MAX = 120.0
PRICE_KEYS = ("input", "output", "cache_read", "cache_write")


def _http_post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class _BudgetedClient:
    def __init__(self, output_dir: Path, *, model: str, provider_name: str, prices_per_mtok: dict,
                 budget_usd: float, max_calls: int, max_tokens: int = 4096, temperature: float | None = None,
                 timeout_retries: int = 0, throttle_retries: int = 8,
                 sleep: Callable[[float], None] = time.sleep):
        self.output_dir = Path(output_dir)
        self.model = model
        self.provider_name = provider_name
        if set(prices_per_mtok) != set(PRICE_KEYS):
            raise ProviderError("prices_per_mtok needs exactly %s" % (PRICE_KEYS,))
        self._prices = {k: _number(v, "price " + k) / Decimal(1_000_000) for k, v in prices_per_mtok.items()}
        self.budget = _number(budget_usd, "budget_usd")
        self.max_calls = _tokens(max_calls, "max_calls")
        self.max_tokens = _tokens(max_tokens, "max_tokens")
        if not self.max_tokens:
            raise ProviderError("max_tokens must be positive")
        self.temperature = None if temperature is None else float(_number(temperature, "temperature"))
        self.timeout_retries = _tokens(timeout_retries, "timeout_retries")
        self.throttle_retries = _tokens(throttle_retries, "throttle_retries")
        self._sleep = sleep
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if (self.output_dir / "budget.json").exists():
            raise ProviderError("Existing budget ledger: use a fresh output directory")
        self._estimated = self._reserved = Decimal(0)
        self._requests = self._completed = self._usage_requests = 0
        self._prompt = self._completion = self._cached = self._cache_write = 0
        self._timeouts_retried = self._throttles_retried = 0
        self._latency = 0.0
        self._stopped = False
        self._save_budget()

    def _atomic_json(self, filename: str, value: Any) -> None:
        fd, temp = tempfile.mkstemp(prefix="." + filename, dir=self.output_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(value, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.output_dir / filename)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _save_budget(self) -> None:
        self._atomic_json("budget.json", self.summary())

    def _log(self, record: dict) -> None:
        with (self.output_dir / "requests.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _reserve_and_run(self, url: str, body: dict, tag: str, send: Callable[[str, bytes], tuple[int, bytes]]) -> dict:
        if self._stopped:
            raise ProviderError("Client stopped after a previous failed attempt")
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        input_price = max(self._prices["input"], self._prices["cache_write"])
        reservation = (len(encoded) * input_price + self.max_tokens * self._prices["output"]) * SAFETY_MARGIN
        timeouts = throttled = 0
        while True:
            if self._requests >= self.max_calls or self._estimated + self._reserved + reservation > self.budget:
                raise BudgetExceeded("Request would exceed the dollar or request cap")
            self._reserved += reservation
            self._requests += 1
            self._stopped = True
            self._save_budget()
            attempt = timeouts + throttled
            call_tag = f"{tag}/retry{attempt}" if attempt else tag
            start = time.monotonic()
            status, raw, failure = None, None, None
            try:
                status, raw = send(url, encoded)
            except (TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
                failure = type(exc).__name__
            latency = time.monotonic() - start
            self._latency += latency
            parsed = None
            if raw is not None:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    failure = "invalid_json"
            self._log({"tag": call_tag, "url": url, "request": body, "status": status,
                       "response": parsed, "latency_seconds": latency, "transport_error": failure})
            try:
                if failure is not None or (status is not None and status >= 500 and status != 529):
                    if timeouts == self.timeout_retries:
                        raise TransportTimeout(f"{self.provider_name} transport/server failure: {failure or status}")
                    timeouts += 1
                    self._timeouts_retried += 1
                    continue
                if status in (429, 529):
                    if throttled == self.throttle_retries:
                        raise RateLimited(f"{self.provider_name} throttled: HTTP {status}")
                    self._reserved -= reservation
                    throttled += 1
                    self._throttles_retried += 1
                    self._sleep(min(THROTTLE_BACKOFF * 2 ** (throttled - 1), THROTTLE_BACKOFF_MAX))
                    continue
                if status != 200 or not isinstance(parsed, dict):
                    detail = (parsed or {}).get("error") if isinstance(parsed, dict) else None
                    raise ProviderError(f"{self.provider_name} HTTP {status}: {str(detail)[:300]}")
                return parsed, reservation
            finally:
                self._save_budget()

    def _account(self, prompt: int, completion: int, cached: int, cache_write: int, reservation: Decimal) -> None:
        fresh = max(prompt - cached - cache_write, 0)
        self._estimated += (fresh * self._prices["input"] + cached * self._prices["cache_read"]
                            + cache_write * self._prices["cache_write"] + completion * self._prices["output"])
        self._usage_requests += 1
        self._prompt += prompt
        self._completion += completion
        self._cached += cached
        self._cache_write += cache_write
        self._reserved -= reservation
        if self._estimated + self._reserved > self.budget:
            raise BudgetExceeded("Reported usage exceeded budget; client stopped")

    def summary(self) -> dict:
        committed = self._estimated + self._reserved
        return {
            "model": self.model, "provider_name": self.provider_name,
            "budget_usd": float(self.budget), "max_calls": self.max_calls,
            "requests": self._requests, "completed_requests": self._completed,
            "usage_accounted_requests": self._usage_requests,
            "usage_unknown_requests": self._requests - self._usage_requests,
            "estimated_cost_usd": float(self._estimated), "reserved_cost_usd": float(self._reserved),
            "budget_committed_usd": float(committed), "remaining_budget_usd": float(self.budget - committed),
            "prompt_tokens": self._prompt, "completion_tokens": self._completion,
            "total_tokens": self._prompt + self._completion,
            "cached_tokens": self._cached, "cache_write_tokens": self._cache_write,
            "latency_seconds": self._latency, "stopped": self._stopped,
            "timeout_retries": self._timeouts_retried, "throttle_retries": self._throttles_retried,
        }


def to_anthropic_messages(messages: list[dict], tools: list[dict] | None, *, cache: bool,
                          include_tool_choice: bool = True) -> tuple[list[dict], list[dict], list[dict] | None, dict | None]:
    system: list[dict] = []
    turns: list[dict] = []

    def add(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})

    for m in messages:
        role = m.get("role")
        if "anthropic_compaction_block" in m:
            if turns:
                raise ProviderError("Anthropic compaction block must appear first in messages")
            turns.append({"role": "assistant", "content": [dict(m["anthropic_compaction_block"])]})
            continue
        content = m.get("content")
        if role == "system":
            if content:
                system.append({"type": "text", "text": content})
        elif role == "user":
            if not isinstance(content, str) or not content:
                raise ProviderError("User message without text")
            add("user", [{"type": "text", "text": content}])
        elif role == "assistant":
            blocks: list[dict] = [{"type": "text", "text": content}] if isinstance(content, str) and content.strip() else []
            for call in m.get("tool_calls") or []:
                fn = call["function"]
                args = fn.get("arguments") or "{}"
                blocks.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                               "input": json.loads(args) if isinstance(args, str) else args})
            if not blocks:
                raise ProviderError("Assistant message with no text or tool calls")
            add("assistant", blocks)
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": content or ""}])
        else:
            raise ProviderError(f"Unknown message role: {role!r}")

    if not turns:
        raise ProviderError("Conversation must contain at least one message")
    if cache:
        if system:
            system[-1]["cache_control"] = {"type": "ephemeral"}
        if turns[-1]["content"] and turns[-1]["content"][-1].get("type") != "compaction":
            turns[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    anthropic_tools = None
    tool_choice = None
    if tools:
        anthropic_tools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                            "input_schema": t["function"]["parameters"]} for t in tools]
        if include_tool_choice:
            tool_choice = {"type": "auto", "disable_parallel_tool_use": True}
    return system, turns, anthropic_tools, tool_choice


class AnthropicCompactionClient(_BudgetedClient):
    def __init__(self, output_dir: Path, *, api_key: str, model: str, prices_per_mtok: dict,
                 budget_usd: float, max_calls: int, max_tokens: int = 4096, temperature: float | None = None,
                 timeout: float = 600.0, timeout_retries: int = 0, throttle_retries: int = 8,
                 prompt_cache: bool = True, transport: Callable[[str, dict[str, str], bytes], tuple[int, bytes]] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        super().__init__(output_dir, model=model, provider_name="Anthropic", prices_per_mtok=prices_per_mtok,
                         budget_usd=budget_usd, max_calls=max_calls, max_tokens=max_tokens,
                         temperature=temperature, timeout_retries=timeout_retries, throttle_retries=throttle_retries,
                         sleep=sleep)
        self._key = api_key
        self._timeout = timeout
        self.prompt_cache = prompt_cache
        self._transport = transport or (lambda url, headers, body: _http_post(url, headers, body, self._timeout))

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._key,
            "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": ANTHROPIC_COMPACT_BETA,
            "content-type": "application/json",
        }

    def _usage_from(self, parsed: dict) -> dict:
        usage = parsed.get("usage") or {}
        read = usage.get("cache_read_input_tokens") or 0
        written = usage.get("cache_creation_input_tokens") or 0
        prompt = (usage.get("input_tokens") or 0) + read + written
        completion = usage.get("output_tokens") or 0
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": written}}

    def complete(self, messages: list[dict], *, tools: list[dict] | None = None, json_mode: bool = False, tag: str = "") -> dict:
        if json_mode:
            raise ProviderError("json_mode is not supported by AnthropicCompactionClient")
        system, turns, anthropic_tools, tool_choice = to_anthropic_messages(messages, tools, cache=self.prompt_cache)
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens, "messages": turns}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if system:
            body["system"] = system
        if anthropic_tools:
            body["tools"] = anthropic_tools
            body["tool_choice"] = tool_choice
        parsed, reservation = self._reserve_and_run(
            ANTHROPIC_URL, body, tag, lambda url, encoded: self._transport(url, self._headers(), encoded)
        )
        usage = self._usage_from(parsed)
        self._account(usage["prompt_tokens"], usage["completion_tokens"],
                      usage["prompt_tokens_details"]["cached_tokens"],
                      usage["prompt_tokens_details"]["cache_write_tokens"], reservation)
        texts, calls = [], []
        for block in parsed.get("content") or []:
            if block.get("type") == "text":
                texts.append(block["text"])
            elif block.get("type") == "tool_use":
                calls.append({"id": block["id"], "type": "function",
                              "function": {"name": block["name"], "arguments": json.dumps(block.get("input", {}))}})
        stop_map = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length"}
        finish = stop_map.get(parsed.get("stop_reason"), parsed.get("stop_reason"))
        if finish not in ("stop", "tool_calls"):
            raise ProviderError(f"Anthropic response ended with {parsed.get('stop_reason')}")
        out: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
        if calls:
            out["tool_calls"] = calls
        self._completed += 1
        self._stopped = False
        self._save_budget()
        return {"id": parsed.get("id"), "choices": [{"finish_reason": finish, "message": out}], "usage": usage}

    def compact_history(self, system_text: str, history: list[dict], *, tools: list[dict] | None = None,
                        instructions: str | None = None, tag: str = "") -> tuple[list[dict], dict]:
        full = ([{"role": "system", "content": system_text}] if system_text else []) + list(history)
        system, turns, anthropic_tools, _ = to_anthropic_messages(
            full, tools, cache=self.prompt_cache, include_tool_choice=False
        )
        compaction_param: dict[str, Any] = {"type": "summarize"}
        if instructions:
            compaction_param["instructions"] = instructions
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max(self.max_tokens, 4096),
            "messages": turns,
            "compaction": compaction_param,
        }
        if system:
            body["system"] = system
        if anthropic_tools:
            body["tools"] = anthropic_tools
        parsed, reservation = self._reserve_and_run(
            ANTHROPIC_URL, body, tag, lambda url, encoded: self._transport(url, self._headers(), encoded)
        )
        usage = self._usage_from(parsed)
        self._account(usage["prompt_tokens"], usage["completion_tokens"],
                      usage["prompt_tokens_details"]["cached_tokens"],
                      usage["prompt_tokens_details"]["cache_write_tokens"], reservation)
        stop_reason = parsed.get("stop_reason")
        blocks = [b for b in (parsed.get("content") or []) if b.get("type") == "compaction"]
        if stop_reason != "compaction" or len(blocks) != 1:
            raise ProviderError(f"Anthropic compaction failed: stop_reason={stop_reason!r}, blocks={len(blocks)}")
        block = blocks[0]
        summary = block.get("content") or ""
        self._completed += 1
        self._stopped = False
        self._save_budget()
        new_history = [{"role": "assistant", "anthropic_compaction_block": block}]
        return new_history, {
            "skipped": False,
            "compactor": "anthropic_api",
            "stop_reason": stop_reason,
            "summary": summary,
            "summary_chars": len(summary),
            "compaction_block": block,
            "usage": usage,
        }


def to_openai_responses_input(messages: list[dict]) -> tuple[str | None, list[dict]]:
    instructions: list[str] = []
    items: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "openai_compacted":
            items.extend(m.get("items") or [])
            continue
        if role == "system":
            if m.get("content"):
                instructions.append(m["content"])
        elif role == "user":
            items.append({"type": "message", "role": "user", "content": m.get("content") or ""})
        elif role == "assistant":
            if m.get("content"):
                items.append({"type": "message", "role": "assistant", "content": m["content"]})
            for call in m.get("tool_calls") or []:
                fn = call["function"]
                args = fn.get("arguments") or "{}"
                items.append({
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": fn["name"],
                    "arguments": args if isinstance(args, str) else json.dumps(args),
                })
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m.get("content") or ""})
        else:
            raise ProviderError(f"Unknown message role: {role!r}")
    return ("\n\n".join(instructions) if instructions else None), items


class OpenAIResponsesClient(_BudgetedClient):
    def __init__(self, output_dir: Path, *, api_key: str, model: str, prices_per_mtok: dict,
                 budget_usd: float, max_calls: int, max_tokens: int = 4096, temperature: float | None = None,
                 reasoning_effort: str | None = None, timeout: float = 600.0, timeout_retries: int = 0,
                 throttle_retries: int = 8,
                 transport: Callable[[str, dict[str, str], bytes], tuple[int, bytes]] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        super().__init__(output_dir, model=model, provider_name="OpenAI", prices_per_mtok=prices_per_mtok,
                         budget_usd=budget_usd, max_calls=max_calls, max_tokens=max_tokens,
                         temperature=temperature, timeout_retries=timeout_retries, throttle_retries=throttle_retries,
                         sleep=sleep)
        self._key = api_key
        self._reasoning_effort = reasoning_effort
        self._timeout = timeout
        self._transport = transport or (lambda url, headers, body: _http_post(url, headers, body, self._timeout))

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}

    def _usage_from(self, parsed: dict) -> dict:
        usage = parsed.get("usage") or {}
        prompt = usage.get("input_tokens") or 0
        completion = usage.get("output_tokens") or 0
        cached = (usage.get("input_tokens_details") or {}).get("cached_tokens") or 0
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
                "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": 0}}

    def complete(self, messages: list[dict], *, tools: list[dict] | None = None, json_mode: bool = False, tag: str = "") -> dict:
        if json_mode:
            raise ProviderError("json_mode is not supported by OpenAIResponsesClient")
        instructions, items = to_openai_responses_input(messages)
        body: dict[str, Any] = {
            "model": self.model,
            "input": items,
            "store": False,
            "max_output_tokens": self.max_tokens,
        }
        if instructions:
            body["instructions"] = instructions
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self._reasoning_effort:
            body["reasoning"] = {"effort": self._reasoning_effort}
        if tools:
            body["tools"] = [{"type": "function", "name": t["function"]["name"],
                              "description": t["function"].get("description", ""),
                              "parameters": t["function"]["parameters"]} for t in tools]
            body["parallel_tool_calls"] = False
        parsed, reservation = self._reserve_and_run(
            OPENAI_RESPONSES_URL, body, tag, lambda url, encoded: self._transport(url, self._headers(), encoded)
        )
        usage = self._usage_from(parsed)
        self._account(usage["prompt_tokens"], usage["completion_tokens"],
                      usage["prompt_tokens_details"]["cached_tokens"], 0, reservation)
        texts, calls = [], []
        for item in parsed.get("output") or []:
            kind = item.get("type")
            if kind == "message":
                for part in item.get("content") or []:
                    if part.get("type") in ("output_text", "text") and part.get("text"):
                        texts.append(part["text"])
            elif kind == "function_call":
                calls.append({"id": item["call_id"], "type": "function",
                              "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"}})
        status = parsed.get("status")
        if status not in (None, "completed"):
            raise ProviderError(f"OpenAI Responses ended with status={status!r}")
        finish = "tool_calls" if calls else "stop"
        out: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
        if calls:
            out["tool_calls"] = calls
        self._completed += 1
        self._stopped = False
        self._save_budget()
        return {"id": parsed.get("id"), "choices": [{"finish_reason": finish, "message": out}], "usage": usage}

    def compact_history(self, system_text: str, history: list[dict], *, tools: list[dict] | None = None,
                        tag: str = "") -> tuple[list[dict], dict]:
        full = ([{"role": "system", "content": system_text}] if system_text else []) + list(history)
        instructions, items = to_openai_responses_input(full)
        body: dict[str, Any] = {"model": self.model, "input": items}
        if instructions:
            body["instructions"] = instructions
        parsed, reservation = self._reserve_and_run(
            OPENAI_COMPACT_URL, body, tag, lambda url, encoded: self._transport(url, self._headers(), encoded)
        )
        usage = self._usage_from(parsed)
        self._account(usage["prompt_tokens"], usage["completion_tokens"],
                      usage["prompt_tokens_details"]["cached_tokens"], 0, reservation)
        output = parsed.get("output")
        if not isinstance(output, list) or not output:
            raise ProviderError("OpenAI /responses/compact returned empty output")
        self._completed += 1
        self._stopped = False
        self._save_budget()
        new_history = [{"role": "openai_compacted", "items": output}]
        return new_history, {
            "skipped": False,
            "compactor": "openai_responses_compact",
            "summary": "",
            "summary_chars": 0,
            "output_items_count": len(output),
            "output_item_types": [item.get("type") for item in output],
            "usage": usage,
        }
