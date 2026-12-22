"""Cost arithmetic and the upper-bound estimate used to reserve budget.

All money is integer micro-USD. Prices are micro-USD per 1M tokens.
"""

import json
import math

from modelcircuit.schemas.openai import ChatCompletionRequest

# Request fields that add prompt tokens beyond `messages`.
_PROMPT_EXTRAS = ("tools", "functions", "response_format")
_PER_MESSAGE_OVERHEAD_TOKENS = 4
_SAFETY_FACTOR = 1.2


def cost_micros(tokens: int, price_per_mtok: int) -> int:
    """Rounds up, so rounding never undercharges."""
    return -(-tokens * price_per_mtok // 1_000_000)


def estimate_prompt_tokens(body: ChatCompletionRequest) -> int:
    """Deliberately pessimistic (about 3 chars per token, plus 20%); no tokenizer dependency."""
    chars = 0
    for message in body.messages:
        content = message.content
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                text = part.get("text")
                chars += len(text) if isinstance(text, str) else len(json.dumps(part))
    extras = body.model_extra or {}
    for name in _PROMPT_EXTRAS:
        if name in extras:
            chars += len(json.dumps(extras[name]))
    base = math.ceil(chars / 3) + _PER_MESSAGE_OVERHEAD_TOKENS * len(body.messages)
    return math.ceil(base * _SAFETY_FACTOR)


def apply_output_cap(body: ChatCompletionRequest, cap: int) -> int:
    """Makes sure the request asks for at most `cap` output tokens, and returns that bound.

    Client values above the cap are lowered; if the client set neither field, `max_tokens` is
    set to the cap. Without this, a reservation would have no upper bound.
    """
    if body.max_tokens is not None:
        body.max_tokens = min(body.max_tokens, cap)
    if body.max_completion_tokens is not None:
        body.max_completion_tokens = min(body.max_completion_tokens, cap)
    if body.max_tokens is None and body.max_completion_tokens is None:
        body.max_tokens = cap
    return max(v for v in (body.max_tokens, body.max_completion_tokens) if v is not None)
