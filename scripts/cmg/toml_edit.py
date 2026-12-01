"""Non-destructive TOML reader and surgical section editor (stdlib-only, Py 3.9+)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore


SECTION_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
KEY_VALUE_RE = re.compile(r'^(\s*)([A-Za-z0-9_.-]+|"[^"]+"|\'[^\']+\')(\s*=\s*)(.*)$')


def default_codex_dir() -> Path:
    return Path.home() / ".codex"


def default_config_path() -> Path:
    return default_codex_dir() / "config.toml"


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _split_section_path(header: str) -> List[str]:
    """Split a TOML table header like `plugins."codex-memory-guard@personal"` into parts."""
    parts: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    i = 0
    while i < len(header):
        ch = header[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < len(header):
                buf.append(ch)
                buf.append(header[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            buf.append(ch)
        else:
            if ch in ('"', "'"):
                in_quote = ch
                buf.append(ch)
            elif ch == ".":
                token = "".join(buf).strip()
                if token:
                    parts.append(_strip_quotes(token))
                buf = []
            else:
                buf.append(ch)
        i += 1
    token = "".join(buf).strip()
    if token:
        parts.append(_strip_quotes(token))
    return parts


def parse_toml(text: str) -> Dict[str, Any]:
    """Parse TOML using stdlib tomllib (3.11+) or a lightweight fallback parser (3.9-3.10)."""
    if tomllib is not None:
        return tomllib.loads(text)

    # Minimal fallback for Python 3.9/3.10 covering Codex config.toml constructs
    root: Dict[str, Any] = {}
    cur = root
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m_sec = SECTION_HEADER_RE.match(line)
        if m_sec:
            parts = _split_section_path(m_sec.group(1))
            cur = root
            for part in parts:
                cur = cur.setdefault(part, {})
            continue
        m_kv = KEY_VALUE_RE.match(line)
        if m_kv:
            k = _strip_quotes(m_kv.group(2))
            v_str = m_kv.group(4).strip()
            # Strip trailing comment outside quotes
            val = _parse_simple_toml_value(v_str)
            cur[k] = val
    return root


def _parse_simple_toml_value(v_str: str) -> Any:
    if v_str.lower() == "true":
        return True
    if v_str.lower() == "false":
        return False
    if v_str.startswith("["):
        # Parse array of strings via JSON fallback where possible
        try:
            return json.loads(v_str.replace("'", '"'))
        except Exception:
            return []
    if v_str.startswith('"'):
        try:
            return json.loads(v_str.split("#")[0].strip())
        except Exception:
            return _strip_quotes(v_str)
    if v_str.startswith("'"):
        end = v_str.find("'", 1)
        if end != -1:
            return v_str[1:end]
    try:
        if "." in v_str:
            return float(v_str.split("#")[0].strip())
        return int(v_str.split("#")[0].strip())
    except ValueError:
        return v_str


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        return {}
    return parse_toml(cfg_path.read_text(encoding="utf-8"))


def format_toml_value(value: Any) -> str:
    """Format a Python primitive or list of primitives as valid TOML."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(format_toml_value(v) for v in value) + "]"
    raise TypeError(f"Unsupported TOML value type: {type(value)}")


def format_section_header(section_path: List[str]) -> str:
    formatted: List[str] = []
    for part in section_path:
        if re.fullmatch(r"[A-Za-z0-9_-]+", part):
            formatted.append(part)
        else:
            formatted.append(json.dumps(part, ensure_ascii=False))
    return "[" + ".".join(formatted) + "]"


def _find_section_bounds(lines: List[str], section_path: List[str]) -> Optional[Tuple[int, int]]:
    """Return (header_index, exclusive_end_index) for exact section_path, or None."""
    target = list(section_path)
    for idx, line in enumerate(lines):
        m = SECTION_HEADER_RE.match(line)
        if not m:
            continue
        if _split_section_path(m.group(1)) == target:
            end = len(lines)
            for j in range(idx + 1, len(lines)):
                if SECTION_HEADER_RE.match(lines[j]):
                    end = j
                    break
            return idx, end
    return None


def upsert_section_keys(
    text: str,
    section_path: List[str],
    updates: Dict[str, Any],
) -> str:
    """Surgically update or insert keys in a single TOML section while preserving everything else."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    bounds = _find_section_bounds(lines, section_path)

    if bounds is None:
        # Append new section cleanly
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(format_section_header(section_path))
        for k, v in updates.items():
            lines.append(f"{k} = {format_toml_value(v)}")
        out = eol.join(lines) + eol
        _validate_toml(out)
        return out

    start, end = bounds
    remaining = dict(updates)
    new_section: List[str] = [lines[start]]
    i = start + 1
    while i < end:
        line = lines[i]
        m = KEY_VALUE_RE.match(line)
        if m:
            key = _strip_quotes(m.group(2))
            if key in remaining:
                val_raw = m.group(4).strip()
                # Handle multi-line array values by skipping until matching ']'
                if val_raw.startswith("[") and not _brackets_balanced(val_raw):
                    j = i + 1
                    acc = val_raw
                    while j < end and not _brackets_balanced(acc):
                        acc += "\n" + lines[j]
                        j += 1
                    i = j - 1
                indent = m.group(1)
                new_section.append(f"{indent}{key} = {format_toml_value(remaining.pop(key))}")
                i += 1
                continue
        new_section.append(line)
        i += 1

    if remaining:
        # Insert before trailing blank lines of the section
        insert_at = len(new_section)
        while insert_at > 1 and new_section[insert_at - 1].strip() == "":
            insert_at -= 1
        added = [f"{k} = {format_toml_value(v)}" for k, v in remaining.items()]
        new_section[insert_at:insert_at] = added

    merged = lines[:start] + new_section + lines[end:]
    out = eol.join(merged) + (eol if text.endswith(("\n", "\r\n")) or not text else "")
    _validate_toml(out)
    return out


def remove_section(text: str, section_path: List[str]) -> str:
    """Surgically remove a TOML section if present."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    bounds = _find_section_bounds(lines, section_path)
    if bounds is None:
        return text
    start, end = bounds
    # Also remove one preceding blank line if it would leave double blanks
    if start > 0 and lines[start - 1].strip() == "":
        start -= 1
    merged = lines[:start] + lines[end:]
    out = eol.join(merged).rstrip() + eol if merged else ""
    _validate_toml(out)
    return out


def _brackets_balanced(s: str) -> bool:
    depth = 0
    in_quote: Optional[str] = None
    i = 0
    while i < len(s):
        ch = s[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < len(s):
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                break
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
        i += 1
    return depth <= 0


def _validate_toml(text: str) -> None:
    if tomllib is not None and text.strip():
        tomllib.loads(text)


def write_config_safely(path: Path, new_text: str, create_backup: bool = True) -> Optional[Path]:
    """Validate TOML, create timestamped backup, and atomically write config file."""
    _validate_toml(new_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if create_backup and path.exists():
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        fd, backup_name = tempfile.mkstemp(prefix=f"{path.name}.cmg-backup-{ts}-", dir=path.parent)
        backup_path = Path(backup_name)
        try:
            with os.fdopen(fd, "wb") as dest, path.open("rb") as source:
                shutil.copyfileobj(source, dest)
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise

    fd, tmp_name = tempfile.mkstemp(prefix=".cmg-tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new_text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup_path
