"""Zero-dependency safe YAML 1.2 subset parser and deterministic emitter."""
from __future__ import annotations

import json
import re
from typing import Any

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)\Z")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?\Z")
_LEADING_ZERO_RE = re.compile(r"^0\d+\Z")
_UNQUOTED_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")
_BOOL_WORDS = frozenset({"true", "false", "yes", "no", "on", "off", "null", "~"})


def _strip_inline_comment(text: str) -> str:
    in_sq = False
    in_dq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'" and not in_dq:
            if in_sq and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            if in_dq and ch == '"' and i > 0 and text[i - 1] == "\\":
                i += 1
                continue
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq:
            if i == 0 or text[i - 1].isspace():
                return text[:i].rstrip()
        i += 1
    return text.rstrip()


def _check_unsafe_prefix(token: str) -> None:
    if not token:
        return
    if token.startswith("!"):
        raise ValueError(f"YAML tags ('!' / '!!') are disallowed: {token!r}")
    if token.startswith("&"):
        raise ValueError(f"YAML anchors ('&') are disallowed: {token!r}")
    if token.startswith("*"):
        raise ValueError(f"YAML aliases ('*') are disallowed: {token!r}")


def _parse_single_quoted(raw: str) -> str:
    return raw[1:-1].replace("''", "'")


def _parse_double_quoted(raw: str) -> str:
    return json.loads(raw)


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("'") and s.endswith("'") and len(s) >= 2:
        return _parse_single_quoted(s)
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return _parse_double_quoted(s)
    _check_unsafe_prefix(s)

    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("[") and s.endswith("]"):
        return _parse_flow_list(s)
    if s.startswith("{") and s.endswith("}"):
        obj = json.loads(s)
        if isinstance(obj, dict) and "<<" in obj:
            raise ValueError("YAML merge keys ('<<:') are disallowed.")
        return obj

    low = s.lower()
    if low in {"null", "~"}:
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _LEADING_ZERO_RE.fullmatch(s):
        return s
    if _INT_RE.fullmatch(s):
        return int(s)
    if _FLOAT_RE.fullmatch(s):
        return float(s)
    return s


def _parse_flow_list(raw: str) -> list[Any]:
    inner = raw[1:-1].strip()
    if not inner:
        return []
    items: list[Any] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "'" and not in_dq:
            if in_sq and i + 1 < n and inner[i + 1] == "'":
                cur.append("''")
                i += 2
                continue
            in_sq = not in_sq
            cur.append(ch)
        elif ch == '"' and not in_sq:
            if in_dq and i > 0 and inner[i - 1] == "\\":
                cur.append(ch)
                i += 1
                continue
            in_dq = not in_dq
            cur.append(ch)
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
                cur.append(ch)
            elif ch in "]}":
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                items.append(_parse_scalar("".join(cur)))
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(_parse_scalar(tail))
    return items


def _split_key_value(content: str) -> tuple[str, str] | None:
    in_sq = False
    in_dq = False
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch == "'" and not in_dq:
            if in_sq and i + 1 < n and content[i + 1] == "'":
                i += 2
                continue
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            if in_dq and i > 0 and content[i - 1] == "\\":
                i += 1
                continue
            in_dq = not in_dq
        elif ch == ":" and not in_sq and not in_dq:
            if i + 1 == n or content[i + 1].isspace():
                return content[:i].strip(), content[i + 1 :].strip()
        i += 1
    return None


def _parse_key(raw_key: str) -> str:
    _check_unsafe_prefix(raw_key)
    if raw_key == "<<":
        raise ValueError("YAML merge keys ('<<:') are disallowed.")
    if raw_key.startswith("'") and raw_key.endswith("'") and len(raw_key) >= 2:
        return _parse_single_quoted(raw_key)
    if raw_key.startswith('"') and raw_key.endswith('"') and len(raw_key) >= 2:
        return _parse_double_quoted(raw_key)
    return raw_key


class _YamlParser:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.idx = 0
        self.n = len(lines)

    def _peek_non_empty(self) -> tuple[int, str] | None:
        j = self.idx
        while j < self.n:
            raw = self.lines[j]
            stripped = _strip_inline_comment(raw)
            if stripped.strip() and stripped.strip() != "---":
                indent = len(raw) - len(raw.lstrip(" "))
                if "\t" in raw[:indent]:
                    raise ValueError("Tabs are not allowed in YAML indentation.")
                return indent, stripped.lstrip(" ")
            j += 1
        return None

    def _advance_to_next(self) -> tuple[int, str] | None:
        while self.idx < self.n:
            raw = self.lines[self.idx]
            stripped = _strip_inline_comment(raw)
            if stripped.strip() and stripped.strip() != "---":
                indent = len(raw) - len(raw.lstrip(" "))
                if "\t" in raw[:indent]:
                    raise ValueError("Tabs are not allowed in YAML indentation.")
                return indent, stripped.lstrip(" ")
            self.idx += 1
        return None

    def _parse_block_scalar(self, parent_indent: int, indicator: str) -> str:
        style = indicator[0]
        chomp = indicator[1] if len(indicator) > 1 else ""
        self.idx += 1
        collected: list[str] = []
        block_indent: int | None = None

        while self.idx < self.n:
            raw = self.lines[self.idx]
            if not raw.strip():
                collected.append("")
                self.idx += 1
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent <= parent_indent:
                break
            if block_indent is None:
                block_indent = indent
            collected.append(raw[block_indent:] if len(raw) >= block_indent else raw.lstrip(" "))
            self.idx += 1

        # Trim trailing empty lines for chomp calculation
        trailing_newlines = 0
        while collected and collected[-1] == "":
            collected.pop()
            trailing_newlines += 1

        if style == ">":
            text = " ".join(part if part != "" else "\n" for part in collected)
            text = re.sub(r" *\n *", "\n", text)
        else:
            text = "\n".join(collected)

        if chomp == "-":
            return text
        if chomp == "+":
            return text + "\n" * (1 + trailing_newlines)
        return (text + "\n") if collected else ""

    def parse_node(self, min_indent: int) -> Any:
        nxt = self._advance_to_next()
        if nxt is None:
            return None
        indent, content = nxt
        if indent < min_indent:
            return None
        if content == "-" or content.startswith("- "):
            return self._parse_seq(indent)
        if _split_key_value(content) is not None:
            return self._parse_map(indent)
        self.idx += 1
        return _parse_scalar(content)

    def _parse_seq(self, base_indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            nxt = self._advance_to_next()
            if nxt is None:
                break
            indent, content = nxt
            if indent != base_indent or not (content == "-" or content.startswith("- ")):
                break

            rest = content[1:].lstrip(" ")
            if not rest:
                self.idx += 1
                child_peek = self._peek_non_empty()
                if child_peek is not None and child_peek[0] > base_indent:
                    items.append(self.parse_node(base_indent + 1))
                else:
                    items.append(None)
                continue

            kv = _split_key_value(rest)
            if kv is not None:
                # Compact mapping inside sequence item: `- key: val`
                item_indent = base_indent + 2
                first_key = _parse_key(kv[0])
                first_val_raw = kv[1]
                mapping: dict[str, Any] = {}
                if first_val_raw in {"|", "|-", "|+", ">", ">-"}:
                    mapping[first_key] = self._parse_block_scalar(base_indent, first_val_raw)
                elif first_val_raw == "":
                    self.idx += 1
                    cp = self._peek_non_empty()
                    if cp is not None and cp[0] >= item_indent:
                        mapping[first_key] = self.parse_node(item_indent)
                    else:
                        mapping[first_key] = None
                else:
                    self.idx += 1
                    mapping[first_key] = _parse_scalar(first_val_raw)

                # Consume remaining keys indented at `item_indent`
                while True:
                    cp = self._advance_to_next()
                    if cp is None or cp[0] < item_indent:
                        break
                    if cp[0] == item_indent and not (cp[1] == "-" or cp[1].startswith("- ")):
                        sub_kv = _split_key_value(cp[1])
                        if sub_kv is None:
                            break
                        sk = _parse_key(sub_kv[0])
                        sv_raw = sub_kv[1]
                        if sv_raw in {"|", "|-", "|+", ">", ">-"}:
                            mapping[sk] = self._parse_block_scalar(item_indent, sv_raw)
                        elif sv_raw == "":
                            self.idx += 1
                            cp2 = self._peek_non_empty()
                            if cp2 is not None and cp2[0] > item_indent:
                                mapping[sk] = self.parse_node(item_indent + 1)
                            else:
                                mapping[sk] = None
                        else:
                            self.idx += 1
                            mapping[sk] = _parse_scalar(sv_raw)
                    else:
                        break
                items.append(mapping)
            else:
                self.idx += 1
                items.append(_parse_scalar(rest))
        return items

    def _parse_map(self, base_indent: int) -> dict[str, Any]:
        mapping: dict[str, Any] = {}
        while True:
            nxt = self._advance_to_next()
            if nxt is None:
                break
            indent, content = nxt
            if indent != base_indent or content == "-" or content.startswith("- "):
                break
            kv = _split_key_value(content)
            if kv is None:
                break
            key = _parse_key(kv[0])
            val_raw = kv[1]
            if val_raw in {"|", "|-", "|+", ">", ">-"}:
                mapping[key] = self._parse_block_scalar(base_indent, val_raw)
            elif val_raw == "":
                self.idx += 1
                cp = self._peek_non_empty()
                if cp is not None and (
                    cp[0] > base_indent
                    or (cp[0] == base_indent and (cp[1] == "-" or cp[1].startswith("- ")))
                ):
                    mapping[key] = self.parse_node(cp[0])
                else:
                    mapping[key] = None
            else:
                self.idx += 1
                mapping[key] = _parse_scalar(val_raw)
        return mapping


def safe_load(text: str) -> Any:
    """Safely parse a YAML 1.2 subset string (or JSON) without tags, anchors, or aliases."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    if stripped.startswith("{") or stripped.startswith("["):
        obj = json.loads(stripped)
        return obj
    parser = _YamlParser(text.splitlines())
    return parser.parse_node(0)


def _needs_quoting(s: str) -> bool:
    if s == "" or s != s.strip():
        return True
    if s[0] in "-?:,[]{}#&*!|>'\"%@`":
        return True
    if ": " in s or " #" in s or "\t" in s or "\r" in s:
        return True
    low = s.lower()
    if low in _BOOL_WORDS or _LEADING_ZERO_RE.fullmatch(s) or _INT_RE.fullmatch(s) or _FLOAT_RE.fullmatch(s):
        return True
    return False


def _format_scalar(val: Any, allow_unicode: bool) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    if _needs_quoting(s) or (not allow_unicode and not s.isascii()):
        return json.dumps(s, ensure_ascii=not allow_unicode)
    return s


def _format_key(k: Any, allow_unicode: bool) -> str:
    s = str(k)
    if _UNQUOTED_SAFE_KEY_RE.fullmatch(s) and s.lower() not in _BOOL_WORDS:
        return s
    return json.dumps(s, ensure_ascii=not allow_unicode)


def _dump_lines(obj: Any, indent: int, sort_keys: bool, allow_unicode: bool) -> list[str]:
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return [f"{pad}{{}}"]
        lines: list[str] = []
        keys = sorted(obj.keys(), key=str) if sort_keys else list(obj.keys())
        for k in keys:
            v = obj[k]
            fk = _format_key(k, allow_unicode)
            if isinstance(v, str) and "\n" in v:
                has_trail = v.endswith("\n")
                header = "|" if has_trail else "|-"
                lines.append(f"{pad}{fk}: {header}")
                body = v[:-1] if has_trail else v
                for bline in body.split("\n"):
                    lines.append(f"{pad}  {bline}" if bline else "")
            elif isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{fk}: {{}}")
                else:
                    lines.append(f"{pad}{fk}:")
                    lines.extend(_dump_lines(v, indent + 2, sort_keys, allow_unicode))
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{fk}: []")
                else:
                    lines.append(f"{pad}{fk}:")
                    lines.extend(_dump_lines(v, indent + 2, sort_keys, allow_unicode))
            else:
                lines.append(f"{pad}{fk}: {_format_scalar(v, allow_unicode)}")
        return lines

    if isinstance(obj, list):
        if not obj:
            return [f"{pad}[]"]
        lines = []
        for item in obj:
            if isinstance(item, dict) and item:
                child_lines = _dump_lines(item, indent + 2, sort_keys, allow_unicode)
                first = child_lines[0][indent + 2 :]
                lines.append(f"{pad}- {first}")
                lines.extend(child_lines[1:])
            elif isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines.extend(_dump_lines(item, indent + 2, sort_keys, allow_unicode))
            elif isinstance(item, str) and "\n" in item:
                has_trail = item.endswith("\n")
                header = "|" if has_trail else "|-"
                lines.append(f"{pad}- {header}")
                body = item[:-1] if has_trail else item
                for bline in body.split("\n"):
                    lines.append(f"{pad}  {bline}" if bline else "")
            else:
                lines.append(f"{pad}- {_format_scalar(item, allow_unicode)}")
        return lines

    return [f"{pad}{_format_scalar(obj, allow_unicode)}"]


def safe_dump(data: Any, sort_keys: bool = False, allow_unicode: bool = True) -> str:
    """Serialize Python dicts/lists/scalars into deterministic 2-space block YAML."""
    return "\n".join(_dump_lines(data, 0, sort_keys=sort_keys, allow_unicode=allow_unicode)) + "\n"
