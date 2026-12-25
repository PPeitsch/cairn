import json

from cairn import usage
from cairn.cli import main


def _reply(mid, inp, cw, cr, out, side=False, model="claude-opus-5-5", ts="2026-12-09T10:00:00Z"):
    return json.dumps({"type": "assistant", "isSidechain": side, "timestamp": ts, "message": {
        "id": mid, "model": model, "usage": {"input_tokens": inp, "cache_creation_input_tokens": cw,
                                             "cache_read_input_tokens": cr, "output_tokens": out}}})


def _transcript(tmp_path):
    folder = tmp_path / "claude" / "projects" / "-home-x"
    folder.mkdir(parents=True)
    p = folder / "abc-123.jsonl"
    p.write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "hola"}}),
        _reply("m1", 10, 1000, 0, 5),
        _reply("m1", 10, 1000, 0, 50),           # the same reply, later line: this one counts
        _reply("m2", 2, 100, 1000, 20, ts="2026-12-10T01:00:00Z"),
        _reply("s1", 1, 500, 0, 7, side=True, model="claude-haiku-5-5"),
        "not json",
    ]) + "\n")
    sub = folder / "abc-123" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-1.jsonl").write_text(_reply("a1", 3, 200, 300, 4, model="claude-haiku-5-5") + "\n")
    return p


def test_summarize_dedupes_and_splits(tmp_path):
    s = usage.summarize(_transcript(tmp_path))
    assert s["main"] == {"input": 12, "cache_write": 1100, "cache_read": 1000, "output": 70}
    assert s["subagents"] == {"input": 4, "cache_write": 700, "cache_read": 300, "output": 11}
    assert s["turns"] == 2 and s["peak_context"] == 1102 and s["subagent_files"] == 1
    assert s["tokens"] == 2182 + 1015 and s["output"] == 81
    assert list(s["models"]) == ["claude-opus-5-5", "claude-haiku-5-5"]
    ln = usage.line(s, note="mapa")
    assert ln.startswith("- 2026-12-10 · session abc-123 · 3 k tokens (81 output; 3 k in the session) · "
                         "peak context 1 k")
    assert ln.endswith("opus-5-5, haiku-5-5 · subagents 1 k · mapa")


def test_find_by_id_and_env(tmp_path, monkeypatch):
    p = _transcript(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    assert usage.find_transcript("abc-123") == p
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc-123")
    assert usage.find_transcript(None) == p
    assert usage.find_transcript(str(p)) == p


def test_append_section():
    body = "# T\n\n## TL;DR\n\nalgo\n\n## Usage\n\n- uno\n\n## Otra\n\nx\n"
    out = usage.append_section(body, "Usage", "- dos")
    assert "## Usage\n\n- uno\n- dos\n\n## Otra" in out
    out = usage.append_section("# T\n\nalgo\n", "Consumo", "**Corrida**\n- a")
    assert out.endswith("algo\n\n## Consumo\n\n**Corrida**\n- a\n")
    out = usage.append_section(out, "consumo", "**Otra**")
    assert out.endswith("- a\n\n**Otra**\n")


def test_cli_usage_and_append(cfg, tmp_path, capsys):
    p = _transcript(tmp_path)
    assert main(["new", "juego", "mapa", "plan"]) == 0
    name = "2026-03-10_juego_mapa"
    capsys.readouterr()
    assert main(["usage", "--session", str(p), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["turns"] == 2
    assert main(["usage", "--session", str(p)]) == 0
    assert "session abc-123" in capsys.readouterr().out
    assert main(["usage", "--session", str(p), "--doc", name, "--note", "prueba"]) == 0
    assert main(["append", name, "--text", "**Corrida**"]) == 0
    assert main(["append", name, "--section", "Otra cosa", "--text", "- x"]) == 0
    capsys.readouterr()
    assert main(["show", name, "--section", "Usage"]) == 0
    out = capsys.readouterr().out
    assert "prueba" in out and "**Corrida**" in out
    assert main(["append", name, "--text", "  "]) == 1


def test_since_counts_only_later_replies(tmp_path):
    p = _transcript(tmp_path)
    s = usage.summarize(p, since="2026-12-09T10:00:00Z")
    assert s["main"] == {"input": 2, "cache_write": 100, "cache_read": 1000, "output": 20}
    assert s["subagents"] == {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    assert s["turns"] == 1 and s["tokens"] == 1122 and s["since"] == "2026-12-09T10:00:00Z"
    assert usage.line(s, "{tokens}/{total}", total=3197) == "1 k/3 k"


def test_previous_and_remember(tmp_path):
    assert usage.previous(tmp_path, "abc") == ""
    usage.remember(tmp_path, "abc", "")
    assert not (tmp_path / "usage").exists()
    usage.remember(tmp_path, "abc", "2026-12-10T01:00:00Z")
    assert usage.previous(tmp_path, "abc") == "2026-12-10T01:00:00Z"
    (tmp_path / "usage" / "abc.json").write_text("roto")
    assert usage.previous(tmp_path, "abc") == ""


def test_cli_second_line_counts_since_the_first(cfg, tmp_path, capsys):
    p = _transcript(tmp_path)
    assert main(["new", "juego", "mapa", "plan"]) == 0
    name = "2026-03-10_juego_mapa"
    assert main(["usage", "--session", str(p), "--doc", name, "--note", "uno"]) == 0
    with p.open("a") as f:
        f.write(_reply("m3", 5, 0, 2000, 30, ts="2026-12-11T09:00:00Z") + "\n")
    capsys.readouterr()
    assert main(["usage", "--session", str(p), "--json"]) == 0
    j = json.loads(capsys.readouterr().out)
    assert j["turns"] == 1 and j["tokens"] == 2035 and j["session_tokens"] == 3197 + 2035
    assert main(["usage", "--session", str(p), "--json", "--from-start"]) == 0
    assert json.loads(capsys.readouterr().out)["turns"] == 3
    assert main(["usage", "--session", str(p), "--doc", name, "--note", "dos"]) == 0
    capsys.readouterr()
    assert main(["show", name, "--section", "Usage"]) == 0
    out = capsys.readouterr().out
    assert "3 k tokens (81 output; 3 k in the session)" in out and "· uno" in out
    assert "- 2026-12-11 · session abc-123 · 2 k tokens (30 output; 5 k in the session) · " in out
    assert "· 1 turns · opus-5-5 · dos" in out
