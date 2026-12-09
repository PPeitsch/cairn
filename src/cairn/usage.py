"""What a Claude Code session spent, read from its transcript, and appending to a section.

A session's transcript is `<claude config>/projects/<folder>/<session id>.jsonl`; the subagents
it launched, if any, are in `<session id>/subagents/*.jsonl` next to it. Each API reply is an
`assistant` line with `message.usage`; one reply can be written on several lines (one per content
block) with the same `message.id`, so the last line of each id is the one that counts.

    tokens     everything the model processed: input + cache written + cache read + output
    peak       the largest single request of the main conversation (input + cache), that is,
               how full its context window got
    turns      API requests of the main conversation
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from cairn import clock
from cairn.store import CairnError

DEFAULT_FORMAT = ("- {date} · session {session} · {tokens} tokens ({output} output) · "
                  "peak context {peak} · {turns} turns · {models}{subagents}{note}")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def find_transcript(session: str | None) -> Path:
    """`session`: a path to a .jsonl, a session id, or None for the current session
    (CLAUDE_CODE_SESSION_ID, which Claude Code sets for the commands it runs)."""
    if session and session.endswith(".jsonl"):
        p = Path(session).expanduser()
        if not p.is_file():
            raise CairnError(f"usage: {p} does not exist")
        return p
    sid = session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        raise CairnError("usage: no session given and CLAUDE_CODE_SESSION_ID is not set "
                         "(run it from Claude Code, or pass --session <id or .jsonl>)")
    if not re.fullmatch(r"[A-Za-z0-9-]+", sid):
        raise CairnError(f"usage: invalid session id {sid!r}")
    found = sorted((claude_dir() / "projects").glob(f"*/{sid}.jsonl"))
    if not found:
        raise CairnError(f"usage: no transcript for session {sid} under {claude_dir() / 'projects'}")
    return found[0]


def _replies(path: Path) -> list[dict]:
    """The last line of each API reply (by message id), in order."""
    by_id: dict[str, dict] = {}
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") != "assistant" or not isinstance(d.get("message"), dict):
                continue
            m = d["message"]
            if not m.get("usage"):
                continue
            key = m.get("id") or d.get("uuid") or str(len(by_id))
            by_id.pop(key, None)  # keep the order of the last line
            by_id[key] = d
    return list(by_id.values())


def _add(total: dict, u: dict) -> int:
    """Adds a reply's usage to `total`; returns the size of its request (its context)."""
    inp, cw, cr = (u.get(k) or 0 for k in
                   ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    total["input"] += inp
    total["cache_write"] += cw
    total["cache_read"] += cr
    total["output"] += u.get("output_tokens") or 0
    return inp + cw + cr


def summarize(path: Path) -> dict:
    zero = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    main, sub = dict(zero), dict(zero)
    peak = turns = 0
    models: dict[str, int] = {}
    first = last = ""
    for d in _replies(path):
        m = d["message"]
        side = bool(d.get("isSidechain"))
        size = _add(sub if side else main, m["usage"])
        if not side:
            turns += 1
            peak = max(peak, size)
        if m.get("model"):
            models[m["model"]] = models.get(m["model"], 0) + 1
        ts = d.get("timestamp") or ""
        if ts:
            first, last = min(first or ts, ts), max(last, ts)
    agents = sorted((path.parent / path.stem / "subagents").glob("*.jsonl"))
    for a in agents:
        for d in _replies(a):
            _add(sub, d["message"]["usage"])
            if d["message"].get("model"):
                models[d["message"]["model"]] = models.get(d["message"]["model"], 0) + 1
    return {
        "session": path.stem, "transcript": str(path), "first": first, "last": last,
        "main": main, "subagents": sub, "subagent_files": len(agents),
        "tokens": sum(main.values()) + sum(sub.values()),
        "output": main["output"] + sub["output"],
        "peak_context": peak, "turns": turns,
        "models": dict(sorted(models.items(), key=lambda kv: -kv[1])),
    }


def human(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} M"
    if n >= 1_000:
        return f"{n / 1_000:.0f} k"
    return str(n)


def line(s: dict, fmt: str = "", note: str = "") -> str:
    date = (s["last"] or clock.today())[:10]
    sub = sum(s["subagents"].values())
    return (fmt or DEFAULT_FORMAT).format(
        date=date, session=s["session"][:8], tokens=human(s["tokens"]), output=human(s["output"]),
        peak=human(s["peak_context"]), turns=s["turns"],
        models=", ".join(m.removeprefix("claude-") for m in s["models"]) or "-",
        subagents=f" · subagents {human(sub)}" if sub else "",
        note=f" · {note}" if note else "")


def append_section(body: str, section: str, text: str) -> str:
    """`text` at the end of the `## <section>` section; the section is created at the end of the
    body if there is none."""
    text = text.strip("\n")
    lines = body.rstrip("\n").split("\n")
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith("## ") and ln[3:].strip().lower() == section.lower()), None)
    if start is None:
        return "\n".join(lines) + f"\n\n## {section}\n\n{text}\n"
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("## ") or re.match(r"^---\s*$", lines[i])), len(lines))
    content = lines[start + 1:end]
    while content and not content[-1].strip():
        content.pop()
    gap = [""] if content and text.startswith(("#", "**")) else []
    new = [*lines[:start + 1], *(content or [""]), *gap, *text.split("\n")]
    rest = lines[end:]
    return "\n".join(new + ([""] + rest if rest else [])) + "\n"
