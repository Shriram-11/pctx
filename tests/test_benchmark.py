import json
import shutil

import pytest

from benchmarks.corpora import Task
from benchmarks.retrieval import Policy, main, run_trial


RG = shutil.which("rg")
requires_rg = pytest.mark.skipif(RG is None, reason="ripgrep is unavailable")


@requires_rg
def test_rg_fixed_reads_and_gold_independent(tmp_path):
    for name, answer in (("a.md", "First answer."), ("b.md", "Second answer.")):
        (tmp_path / name).write_text(f"# app.mount\n\n{answer}\n", encoding="utf-8")

    policy = Policy(hits=2, reads=2, window_lines=8)
    first = run_trial(tmp_path, Task("first", "app.mount", "First answer."), "rg", 1, policy, RG)
    second = run_trial(tmp_path, Task("second", "app.mount", "Second answer."), "rg", 1, policy, RG)
    assert first["success"] and second["success"]
    assert first["calls"] == second["calls"] == 3
    assert [call["command"] for call in first["trace"]] == [call["command"] for call in second["trace"]]
    assert [call["contains_gold"] for call in first["trace"]] == [False, True, False]
    assert [call["contains_gold"] for call in second["trace"]] == [False, False, True]
    assert first["output_tokens"] == second["output_tokens"]

    one_read = Policy(hits=2, reads=1, window_lines=8)
    miss = run_trial(tmp_path, Task("miss", "app.mount", "Second answer."), "rg", 1, one_read, RG)
    assert not miss["success"] and not miss["error"]
    assert miss["calls"] == 2


@requires_rg
def test_custom_report_indexes_copy_and_scores_unicode(tmp_path, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "entry.md").write_text("# main.py\n\nSet η to 42.\n", encoding="utf-8")
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps([{"id": "entry", "query": "main.py", "gold": "Set η to 42."}]), encoding="utf-8")

    assert main(["--corpus", str(source), "--tasks", str(tasks), "--json", "--pctx-format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    scenario = report["scenarios"][0]
    assert scenario["corpus"]["files"] == 1
    assert scenario["index"]["size_bytes"] > 0
    assert scenario["index"]["stats"]["added"] == 1
    assert not (source / ".pctx").exists()
    assert {method: metrics["successes"] for method, metrics in scenario["summary"].items()} == {"pctx-json": 1, "rg": 1}
    assert all(trial["calls"] == 2 for trial in scenario["trials"])
