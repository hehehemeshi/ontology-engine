"""Hard JSON response budget for CLI and MCP tool outputs."""
from __future__ import annotations

import json
from typing import Any

MAX_CHARS = 8000


def fit(payload: dict[str, Any], list_field: str | None = None, max_chars: int = MAX_CHARS) -> dict[str, Any]:
    """Ensure JSON-serialized *payload* fits within *max_chars*.

    When *list_field* is given, trims trailing items from ``payload[list_field]``
    while preserving ``rows_total`` (the pre-trim count) and setting
    ``truncated=True``. If scalar fields alone exceed *max_chars*, returns a
    compact truncation envelope rather than emitting oversized JSON.
    """
    result = dict(payload)
    if list_field is not None:
        items = list(payload.get(list_field) or [])
        result[list_field] = items
        result.setdefault("rows_total", len(items))
    result.setdefault("truncated", False)
    result["budget_chars"] = max_chars

    encoded = json.dumps(result, default=str, ensure_ascii=False)
    if len(encoded) <= max_chars:
        return result

    if list_field is not None:
        items = result[list_field]
        while items and len(json.dumps(result, default=str, ensure_ascii=False)) > max_chars:
            # Drop in chunks first when huge, then one-by-one near boundary
            drop = max(1, len(items) // 4) if len(items) > 16 else 1
            if drop == 1:
                items.pop()
            else:
                candidate = items[:-drop]
                probe = dict(result)
                probe[list_field] = candidate
                probe["truncated"] = True
                if len(json.dumps(probe, default=str, ensure_ascii=False)) > max_chars:
                    del items[-drop:]
                else:
                    items.pop()
            result["truncated"] = True

    if len(json.dumps(result, default=str, ensure_ascii=False)) > max_chars:
        fallback: dict[str, Any] = {
            "truncated": True,
            "budget_chars": max_chars,
            "note": "Response metadata omitted to fit character budget.",
        }
        if list_field is not None:
            fallback[list_field] = []
            fallback["rows_total"] = result.get("rows_total", 0)
        if "ok" in result:
            fallback["ok"] = result["ok"]
        if "workspace" in result:
            fallback["workspace"] = str(result["workspace"])[:120]
        return fallback

    return result
