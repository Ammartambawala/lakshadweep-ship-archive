"""Thin wrapper around the Anthropic Messages API with structured outputs."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path

import anthropic

from .prompts import SYSTEM

# Model choice (see README). Override with environment variables.
TEXT_MODEL = os.environ.get("EXTRACT_TEXT_MODEL", "claude-haiku-5-5")
PDF_MODEL = os.environ.get("EXTRACT_PDF_MODEL", "claude-sonnet-5-5")
# Used once when the first model's output fails validation.
RETRY_MODEL = {
    "claude-haiku-5-5": "claude-sonnet-5-5",
    "claude-sonnet-5-5": "claude-opus-5-5",
}

# USD per million tokens: input, output, cache read, cache write (5 min).
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
}

EFFORT = {"claude-haiku-5-5": "low", "claude-sonnet-5-5": "medium", "claude-opus-5-5": "medium"}


class ExtractionError(Exception):
    pass


@dataclass
class LlmResult:
    data: dict
    model: str
    usage: dict
    cost_usd: float


_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=4)
    return _client


def cost(model: str, usage) -> float:
    p = PRICES.get(model)
    if not p:
        return 0.0
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return round(
        (usage.input_tokens * p[0] + usage.output_tokens * p[1] + cr * p[2] + cw * p[3]) / 1_000_000, 6
    )


def call(model: str, schema: dict, user_text: str, pdfs: list[Path] = (), max_tokens: int = 32000) -> LlmResult:
    content: list[dict] = []
    for pdf in pdfs:
        content.append(
            {
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": base64.standard_b64encode(pdf.read_bytes()).decode("ascii"),
                },
            }
        )
    content.append({"type": "text", "text": user_text})

    with client().messages.stream(
        model=model,
        max_tokens=max_tokens,
        # The instructions are identical on every call, so cache them.
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": content}],
        output_config={"effort": EFFORT.get(model, "medium"), "format": {"type": "json_schema", "schema": schema}},
    ) as stream:
        msg = stream.get_final_message()

    usage = {
        "input_tokens": msg.usage.input_tokens,
        "output_tokens": msg.usage.output_tokens,
        "cache_read_input_tokens": getattr(msg.usage, "cache_read_input_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(msg.usage, "cache_creation_input_tokens", 0) or 0,
    }
    if msg.stop_reason == "refusal":
        raise ExtractionError(f"{model} declined the request")
    if msg.stop_reason == "max_tokens":
        raise ExtractionError(f"{model} hit max_tokens ({max_tokens})")
    text = next((b.text for b in msg.content if b.type == "text"), None)
    if text is None:
        raise ExtractionError(f"{model} returned no text (stop_reason={msg.stop_reason})")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ExtractionError(f"{model} returned invalid JSON: {e}") from e
    return LlmResult(data=data, model=model, usage=usage, cost_usd=cost(model, msg.usage))
