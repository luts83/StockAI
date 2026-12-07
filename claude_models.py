"""Claude API model IDs and request options.

claude-sonnet-4-5-20250929 was retired on the Claude API on 2026-11-30.
Requests to that ID now fail. claude-haiku-4-5-20251001 is still served,
but it is a legacy model.
"""

SONNET_MODEL = "claude-sonnet-5-5"
HAIKU_MODEL = "claude-haiku-5-5"

# Sonnet 5.5 thinks before answering unless this is set. "disabled" is a 400;
# "between_tools" is the off switch, and only at effort high or below.
# These calls do not use tools, so the response stays plain text.
SONNET_REQUEST = {
    "model": SONNET_MODEL,
    "thinking": {"type": "between_tools"},
    "output_config": {"effort": "high"},
}

# Haiku 5.5 also thinks by default. Translation and JSON extraction stay
# on the old no-thinking path. "disabled" is valid at effort high or below.
HAIKU_REQUEST = {
    "model": HAIKU_MODEL,
    "thinking": {"type": "disabled"},
    "output_config": {"effort": "low"},
}


def message_text(message) -> str:
    """Join text blocks. Sonnet 5.5 can lead with a thinking block."""
    parts = []
    for block in getattr(message, "content", None) or []:
        if getattr(block, "type", None) == "text":
            text = getattr(block, "text", "") or ""
            if text:
                parts.append(text)
    return "".join(parts)
