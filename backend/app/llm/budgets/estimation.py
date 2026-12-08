"""Conservative pre-dispatch token estimation for outgoing LLM requests."""

import json
import math

from app.llm.budgets.contracts import TokenAccountingMode, TokenReservationEstimate
from app.llm.contracts import LLMRequest
from app.llm.providers.gemini import adapt_schema_for_gemini
from app.llm.providers.groq import adapt_schema_for_groq


def _estimate_text_tokens(text: str) -> int:
    """Conservatively estimate BPE tokens for prose, SQL identifiers, and JSON."""
    if not text:
        return 0
    char_est = math.ceil(len(text) / 3.2)
    word_est = math.ceil(len(text.split()) * 1.45)
    return max(char_est, word_est)


def estimate_request_tokens(
    request: LLMRequest,
    *,
    provider_name: str,
    accounting_mode: TokenAccountingMode = TokenAccountingMode.TOTAL,
    safety_margin_ratio: float = 1.15,
    default_max_output_tokens: int = 2048,
) -> TokenReservationEstimate:
    """Estimate conservative input + output token reservation for an outgoing request.

    Includes all messages (system instructions, schema context, history, user question,
    interpreter evidence), message framing overhead, provider-adapted structured output
    schema JSON, and bounded requested completion tokens.
    """
    raw_input_tokens = 8  # Request-level wrapper overhead
    for msg in request.messages:
        raw_input_tokens += 8  # Role/message framing overhead
        raw_input_tokens += _estimate_text_tokens(msg.content)

    if request.response_schema:
        schema_for_provider = request.response_schema
        if provider_name == "groq":
            schema_for_provider = adapt_schema_for_groq(request.response_schema)
        elif provider_name == "gemini":
            schema_for_provider = adapt_schema_for_gemini(request.response_schema)
        schema_text = json.dumps(schema_for_provider, separators=(",", ":"), sort_keys=True)
        raw_input_tokens += _estimate_text_tokens(schema_text) + 16

    estimated_input = max(1, math.ceil(raw_input_tokens * max(1.0, safety_margin_ratio)))
    reserved_output = (
        request.max_tokens if request.max_tokens is not None else default_max_output_tokens
    )
    reserved_output = max(0, reserved_output)

    if accounting_mode == TokenAccountingMode.INPUT_ONLY:
        reserved_total = estimated_input
    else:
        reserved_total = estimated_input + reserved_output

    return TokenReservationEstimate(
        estimated_input_tokens=estimated_input,
        reserved_output_tokens=reserved_output,
        reserved_token_units=reserved_total,
    )
