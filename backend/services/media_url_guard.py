"""Media in requests must be sent inline.

Multimodal content parts (``image_url``, ``audio_url``, ``video_url`` and the
Responses-style ``input_image`` / ``input_file``) may carry either inline data
(a ``data:`` URI) or a URL for the model server to download. The gateway
fronts model servers run by several providers, which differ in what they can
reach and how they handle downloads, so behaviour was not uniform across
models. The gateway therefore accepts inline media only, for every model.

Matching is by shape, not by a list of part types, so a part type added by a
model server later is covered as well: any key ending in ``_url`` whose value
is a string, or an object with a string ``url``, must be a ``data:`` URI.
"""

from typing import Any, Optional

# Subtrees that hold caller-defined JSON Schemas rather than content. A tool
# may legitimately declare a parameter called ``image_url``; that is a name in
# a schema, not something a model server fetches.
_SCHEMA_KEYS = frozenset(
    {
        "tools",
        "functions",
        "tool_choice",
        "function_call",
        "response_format",
        "guided_json",
        "structured_outputs",
        "json_schema",
        "text",  # Responses API output format ({"format": {...schema...}})
    }
)

_MAX_DEPTH = 64


def _is_inline(value: str) -> bool:
    return value.lstrip()[:5].lower() == "data:"


def find_remote_media_url(body: Any) -> Optional[str]:
    """Return the name of the first field that carries a non-inline media URL,
    or ``None`` if the body has none. The URL itself is never returned."""
    stack = [(body, 0, True)]
    while stack:
        node, depth, top = stack.pop()
        if depth > _MAX_DEPTH:
            continue
        if isinstance(node, list):
            stack.extend((item, depth + 1, False) for item in node)
            continue
        if not isinstance(node, dict):
            continue
        for key, value in node.items():
            if not isinstance(key, str):
                continue
            if key.lower().endswith("_url"):
                url = value.get("url") if isinstance(value, dict) else value
                if isinstance(url, str) and url.strip() and not _is_inline(url):
                    return key
            # "text" is only a schema holder at the top level of a Responses
            # request; inside a content part it is the text itself (a string).
            if key in _SCHEMA_KEYS and (key != "text" or top):
                continue
            if isinstance(value, (dict, list)):
                stack.append((value, depth + 1, False))
    return None
