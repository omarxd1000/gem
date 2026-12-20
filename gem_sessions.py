"""Session persistence, @file extraction, and project rules helpers for gem."""

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

SESSIONS_PATH = Path.home() / ".cache" / "gemini-web" / "sessions.json"
MAX_SESSIONS = 20
AT_FILE_RE = re.compile(r"""(?<!\S)@([^\s,;:'"()\[\]]+)""")


def load_sessions() -> list[dict]:
    """Load saved chat sessions from ~/.cache/gemini-web/sessions.json."""
    if not SESSIONS_PATH.exists():
        return []
    try:
        data = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_sessions(sessions: list[dict]) -> None:
    """Persist saved chat sessions atomically with 0600 permissions."""
    SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SESSIONS_PATH.write_text(json.dumps(sessions, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(SESSIONS_PATH, 0o600)


def upsert_session(
    session_id: str,
    title: str,
    model_label: str,
    cwd: str,
    metadata: list,
    messages: list[dict] | None = None,
) -> None:
    """Insert or update a saved session entry keyed by session_id."""
    if not metadata or not metadata[0]:
        return
    existing = next((s for s in load_sessions() if s.get("id") == session_id), None)
    sessions = [s for s in load_sessions() if s.get("id") != session_id]
    clean_title = " ".join(title.split())[:60] or "(untitled)"
    saved_msgs = (
        list(messages)
        if messages is not None
        else list((existing or {}).get("messages") or [])
    )
    entry = {
        "id": session_id,
        "title": clean_title,
        "model": model_label,
        "cwd": cwd,
        "metadata": list(metadata),
        "messages": saved_msgs,
        "updated": time.strftime("%Y-%m-%d %H:%M"),
    }
    sessions.insert(0, entry)
    save_sessions(sessions[:MAX_SESSIONS])


def get_session(selector: str | None) -> dict | None:
    """Return a saved session by id, 1-based index string, or latest when empty."""
    sessions = load_sessions()
    if not sessions:
        return None
    if not selector or not selector.strip():
        return sessions[0]
    key = selector.strip()
    for sess in sessions:
        if sess.get("id") == key:
            return sess
    if key.isdigit():
        idx = int(key) - 1
        if 0 <= idx < len(sessions):
            return sessions[idx]
    return None


def extract_at_files(text: str, cwd: str) -> list[Path]:
    """Find @path tokens in prompt text that resolve to existing files."""
    found: list[Path] = []
    seen: set[Path] = set()
    cwd_path = Path(cwd)
    for match in AT_FILE_RE.finditer(text):
        token = match.group(1)
        candidates = [Path(token).expanduser(), (cwd_path / token).expanduser()]
        for cand in candidates:
            if cand.is_file():
                resolved = cand.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
                break
    return found


def load_context_rules(cfg: dict, cwd: str) -> str:
    """Load local GEMINI.md/AGENTS.md and global GEMINI.md up to context_max_chars."""
    limit = int(cfg.get("context_max_chars", 12000))
    chunks: list[str] = []
    cwd_path = Path(cwd)

    if cfg.get("load_gemini_md", True):
        local_rule = cwd_path / "GEMINI.md"
        if not local_rule.is_file():
            local_rule = cwd_path / "AGENTS.md"
        if local_rule.is_file():
            try:
                chunks.append(local_rule.read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                pass

    if cfg.get("load_global_gemini_md", True):
        global_rule = Path.home() / ".gemini" / "config" / "GEMINI.md"
        if global_rule.is_file():
            if cfg.get("global_gemini_compact", True):
                chunks.append(
                    f"Global rules file available: <read>{global_rule}</read> when needed."
                )
            else:
                try:
                    chunks.append(global_rule.read_text(encoding="utf-8", errors="replace").strip())
                except OSError:
                    pass

    combined = "\n\n".join(c for c in chunks if c)
    if len(combined) > limit:
        combined = combined[:limit] + "\n...[rules truncated]"
    return combined


def _parse_skill_frontmatter(skill_md: Path) -> tuple[str, str]:
    """Extract (name, description) from SKILL.md YAML frontmatter without external deps."""
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return skill_md.parent.name, ""
    lines = text.splitlines()
    name = skill_md.parent.name
    desc_lines: list[str] = []
    if lines and lines[0].strip() == "---":
        in_desc = False
        for raw in lines[1:40]:
            s = raw.strip()
            if s == "---":
                break
            if raw.startswith((" ", "\t")) and in_desc:
                if s:
                    desc_lines.append(s)
                continue
            in_desc = False
            if s.startswith("name:"):
                val = s[5:].strip().strip("'\"")
                if val:
                    name = val
            elif s.startswith("description:"):
                val = s[12:].strip()
                if val in (">", "|", ">-", "|-"):
                    in_desc = True
                elif val:
                    desc_lines.append(val.strip("'\""))
    desc = " ".join(desc_lines).strip()
    if len(desc) > 200:
        desc = desc[:197] + "..."
    return name, desc


def load_skills_index(cfg: dict, cwd: str) -> str:
    """Build an agy-style [AVAILABLE SKILLS] index from local and global skill dirs."""
    if not cfg.get("load_skills", True):
        return ""
    search_dirs = [
        Path(cwd) / ".gemini" / "skills",
        Path.home() / ".gemini" / "config" / "skills",
        Path.home() / ".gemini" / "skills",
    ]
    seen: set[str] = set()
    compact = bool(cfg.get("skills_compact", True))
    by_dir: dict[Path, list[str]] = {}
    entries: list[str] = []
    for base in search_dirs:
        if not base.is_dir():
            continue
        try:
            subdirs = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for d in subdirs:
            skill_md = d / "SKILL.md"
            if not d.is_dir() or not skill_md.is_file():
                continue
            name, desc = _parse_skill_frontmatter(skill_md)
            if name in seen:
                continue
            seen.add(name)
            if compact:
                by_dir.setdefault(base, []).append(d.name)
            else:
                entries.append(f"- {name} ({skill_md}): {desc}" if desc else f"- {name} ({skill_md})")
    if compact:
        if not by_dir:
            return ""
        lines = [f"- {base}/<name>/SKILL.md: {', '.join(names)}" for base, names in by_dir.items()]
        return (
            "[AVAILABLE SKILLS]\n"
            "If a skill applies, <read> its SKILL.md before acting:\n"
            + "\n".join(lines)
            + "\n"
        )
    if not entries:
        return ""
    return (
        "[AVAILABLE SKILLS]\n"
        "If a skill applies to the user's request, you MUST <read>/path/to/SKILL.md</read> "
        "and follow its instructions BEFORE responding or taking action:\n"
        + "\n".join(entries)
        + "\n"
    )


AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _clean_agy_user_text(raw: str) -> str:
    """Extract clean user prompt text from agy's USER_INPUT XML wrapper."""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    text = m.group(1) if m else raw
    text = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.DOTALL)
    return " ".join(text.strip().split())


def list_agy_sessions(limit: int = 15) -> list[dict]:
    """List recent Antigravity CLI conversations sorted by last modified time."""
    if not AGY_BRAIN_DIR.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    for p in AGY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            st = p.stat()
            if st.st_size > 0:
                candidates.append((st.st_mtime, p))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)

    sessions: list[dict] = []
    for mtime, path in candidates[:limit]:
        uuid_str = path.parts[-4]
        title = "(untitled)"
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") == "USER_INPUT" and entry.get("content"):
                        cleaned = _clean_agy_user_text(str(entry["content"]))
                        if cleaned:
                            title = cleaned[:72]
                            break
        except OSError:
            continue
        updated = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        sessions.append(
            {
                "id": uuid_str[:8],
                "uuid": uuid_str,
                "title": title,
                "updated": updated,
                "path": str(path),
            }
        )
    return sessions


def load_agy_context(path_str: str, max_chars: int = 6000) -> str:
    """Load recent User/Assistant turns from an agy transcript.jsonl for gem continuation."""
    path = Path(path_str)
    if not path.is_file():
        return ""
    turns: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = entry.get("type")
                content = str(entry.get("content") or "").strip()
                if not content:
                    continue
                if etype == "USER_INPUT":
                    cleaned = _clean_agy_user_text(content)
                    if cleaned:
                        turns.append(f"User: {cleaned}")
                elif etype == "PLANNER_RESPONSE":
                    turns.append(f"Assistant: {content[:1200]}")
    except OSError:
        return ""

    kept: list[str] = []
    used = 0
    for turn in reversed(turns):
        if used + len(turn) + 2 > max_chars and kept:
            break
        kept.append(turn)
        used += len(turn) + 2
    kept.reverse()
    return "[RESUMED AGY CONVERSATION]\n" + "\n\n".join(kept)
