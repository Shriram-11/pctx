"""Benchmark pctx CLI retrieval against ripgrep plus bounded file reads.

Run from the repository root with ``python -m benchmarks.retrieval``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

from benchmarks.corpora import Task, generate_corpus


REPO = Path(__file__).resolve().parents[1]
PCTX = [sys.executable, "-m", "pctx"]
SCENARIOS = ("few-large", "many-small")


@dataclass(frozen=True)
class Policy:
    hits: int = 5
    reads: int = 3
    window_lines: int = 80
    show_tokens: int = 800
    show_depth: int = 1


def estimate_tokens(text: str) -> int:
    return max(1, len(text.encode("utf-8")) // 4) if text else 0


@dataclass
class Call:
    operation: str
    command: list[str]
    stdout: str
    stderr: str
    elapsed_ms: float
    returncode: int
    error: str | None = None

    def metrics(self, include_output: bool = False) -> dict:
        result = {
            "operation": self.operation,
            "command": self.command,
            "output_tokens": estimate_tokens(self.stdout) + estimate_tokens(self.stderr),
            "elapsed_ms": self.elapsed_ms,
            "returncode": self.returncode,
            "error": self.error,
        }
        if include_output:
            result.update(stdout=self.stdout, stderr=self.stderr)
        return result


def _elapsed(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def _command(root: Path, operation: str, command: list[str], valid_codes: tuple[int, ...] = (0,)) -> Call:
    # Run this checkout even if an older pctx is installed on the machine.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO / "src"), env.get("PYTHONPATH"))))
    env["PYTHONIOENCODING"] = "utf-8"
    start = time.perf_counter()
    try:
        proc = subprocess.run(command, cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        return Call(operation, command, "", str(exc), _elapsed(start), -1, str(exc))
    error = None if proc.returncode in valid_codes else proc.stderr.strip() or f"Exit code {proc.returncode}"
    return Call(operation, command, proc.stdout, proc.stderr, _elapsed(start), proc.returncode, error)


def _search_results(output: str, mode: str) -> list[str]:
    if mode == "json":
        data = json.loads(output)
        results = data["results"] if isinstance(data, dict) else data
        return [result["address"] for result in results]

    if output.strip() == "No results found.":
        return []
    # Text output puts each address at the beginning of its own line. Snippets
    # are indented, and an optional heading follows two spaces.
    pattern = re.compile(r"^(\S.*?\.md(?:#.*?(?=  |$))?)(?:  .*?)?$")
    addresses = [match.group(1) for line in output.splitlines() if (match := pattern.match(line))]
    if not addresses and output.strip():
        raise ValueError("Could not parse pctx text search results")
    return addresses


def retrieve_pctx(root: Path, query: str, policy: Policy, mode: str) -> list[Call]:
    flags = ["--json"] if mode == "json" else []
    search = _command(root, "search", [*PCTX, "search", "--limit", str(policy.hits), *flags, "--", query])
    calls = [search]
    if search.error:
        return calls
    try:
        addresses = list(dict.fromkeys(_search_results(search.stdout, mode)))
    except (ValueError, KeyError, TypeError) as exc:
        search.error = str(exc)
        return calls

    for address in addresses[:policy.reads]:
        calls.append(_command(root, "show", [
            *PCTX, "show", "--depth", str(policy.show_depth), "--max-tokens", str(policy.show_tokens),
            *flags, "--", address,
        ]))
    return calls


def _range_read(root: Path, relative: str, start_line: int, end_line: int) -> Call:
    args = ["read-range", relative, str(start_line), str(end_line)]
    start = time.perf_counter()
    path = (root / relative).resolve()
    try:
        if not path.is_relative_to(root.resolve()):
            raise ValueError(f"Path outside corpus: {relative}")
        with path.open(encoding="utf-8") as stream:
            content = "".join(islice(stream, start_line - 1, end_line))
        output = f"{relative}:{start_line}-{end_line}\n{content}"
        return Call("read-range", args, output, "", _elapsed(start), 0)
    except (OSError, ValueError) as exc:
        return Call("read-range", args, "", str(exc), _elapsed(start), 1, str(exc))


def retrieve_rg(root: Path, query: str, policy: Policy, rg: str) -> list[Call]:
    # Sort by path to make the candidate policy independent of thread scheduling.
    # Ignore ripgrep config and gitignore so the visible Markdown corpus matches pctx.
    search = _command(root, "rg", [
        rg, "--no-config", "--no-ignore", "--fixed-strings", "--ignore-case", "--line-number",
        "--with-filename", "--no-heading", "--color", "never", "--sort", "path",
        "--glob", "*.md", "--", query, ".",
    ], valid_codes=(0, 1))
    calls = [search]
    # Model a grep | head workflow. Only the first N matching lines are exposed
    # and counted as output, while elapsed time includes the full rg scan.
    search.stdout = "".join(search.stdout.splitlines(keepends=True)[:policy.hits])
    if search.error:
        return calls
    visited: list[tuple[str, int, int]] = []
    for line in search.stdout.splitlines():
        match = re.match(r"^(.*?):(\d+):", line)
        if match is None:
            search.error = f"Could not parse rg match: {line!r}"
            break
        relative = Path(match.group(1)).as_posix()
        hit = int(match.group(2))
        if any(relative == path and first <= hit <= last for path, first, last in visited):
            continue
        first = max(1, hit - policy.window_lines // 2)
        last = first + policy.window_lines - 1
        calls.append(_range_read(root, relative, first, last))
        visited.append((relative, first, last))
        if len(visited) >= policy.reads:
            break
    return calls


def _visible_content(call: Call, method: str) -> str:
    """Decode presentation syntax for scoring while preserving literal answer text."""
    if method == "pctx-json" and call.returncode == 0:
        try:
            data = json.loads(call.stdout)
            if call.operation == "show":
                content = data["content"]
                if not isinstance(content, str):
                    raise ValueError("pctx show content is not a string")
                return content
            results = data["results"] if isinstance(data, dict) else data
            fields = [value for result in results for value in (result.get("heading"), result.get("snippet")) if value]
            return "\n".join(fields).replace("<b>", "").replace("</b>", "")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            call.error = call.error or f"Could not decode pctx JSON: {exc}"
            return ""
    if method == "pctx-text" and call.operation == "search":
        return call.stdout.replace("**", "")
    return call.stdout


def run_trial(root: Path, task: Task, method: str, repeat: int, policy: Policy, rg: str,
              include_output: bool = False) -> dict:
    start = time.perf_counter()
    if method == "rg":
        calls = retrieve_rg(root, task.query, policy, rg)
    else:
        calls = retrieve_pctx(root, task.query, policy, method.removeprefix("pctx-"))
    elapsed = _elapsed(start)

    # Gold is used only after all retrieval calls have finished. Every method
    # receives the same query, discovery limit and maximum number of reads.
    trace = []
    for call in calls:
        contains_gold = task.gold in _visible_content(call, method)
        metrics = call.metrics(include_output)
        metrics["contains_gold"] = contains_gold
        trace.append(metrics)
    return {
        "task_id": task.id,
        "method": method,
        "repeat": repeat,
        "success": any(step["contains_gold"] for step in trace),
        "error": any(step["error"] for step in trace),
        "output_tokens": sum(step["output_tokens"] for step in trace),
        "elapsed_ms": elapsed,
        "calls": len(trace),
        "trace": trace,
    }


def _markdown_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*.md")
                  if path.is_file() and not any(part.startswith(".") for part in path.relative_to(root).parts))


def _copy_corpus(source: Path, target: Path) -> None:
    for path in _markdown_files(source):
        destination = target / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


def _file_info(root: Path, files: list[Path]) -> dict:
    digest = hashlib.sha256()
    total_bytes = 0
    for path in files:
        content = path.read_bytes()
        name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(name + b"\0")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
        total_bytes += len(content)
    return {"files": len(files), "bytes": total_bytes, "sha256": digest.hexdigest()}


def _load_tasks(path: Path) -> tuple[Task, ...]:
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        raise ValueError("Task manifest must be a non-empty JSON list")
    tasks: list[Task] = []
    for entry in entries:
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(field), str) or not entry[field].strip()
            for field in ("id", "query", "gold")
        ):
            raise ValueError("Each task requires non-empty string fields id, query and gold")
        tasks.append(Task(entry["id"], entry["query"], entry["gold"]))
    if len({task.id for task in tasks}) != len(tasks):
        raise ValueError("Task ids must be unique")
    return tuple(tasks)


def _summary(trials: list[dict], methods: list[str]) -> dict:
    summary = {}
    for method in methods:
        rows = [row for row in trials if row["method"] == method]
        summary[method] = {
            "trials": len(rows),
            "successes": sum(row["success"] for row in rows),
            "errors": sum(row["error"] for row in rows),
            "output_tokens": sum(row["output_tokens"] for row in rows),
            "calls": sum(row["calls"] for row in rows),
            "median_elapsed_ms": statistics.median(row["elapsed_ms"] for row in rows),
        }
    return summary


def benchmark(root: Path, name: str, tasks: tuple[Task, ...], policy: Policy,
              methods: list[str], repeats: int, rg: str, include_output: bool) -> dict:
    corpus = _file_info(root, _markdown_files(root))
    index = _command(root, "index", [*PCTX, "index", ".", "--json"])
    db = root / ".pctx" / "index.sqlite"
    index_metrics = index.metrics(include_output)
    index_metrics["size_bytes"] = db.stat().st_size if db.is_file() else 0
    if not index.error:
        try:
            index_metrics["stats"] = json.loads(index.stdout)
        except ValueError as exc:
            index_metrics["error"] = str(exc)

    trials = []
    for repeat in range(1, repeats + 1):
        # Rotate method order to reduce the effect of always going first or last.
        rotation = (repeat - 1) % len(methods)
        ordered_methods = methods[rotation:] + methods[:rotation]
        for task in tasks:
            for method in ordered_methods:
                trials.append(run_trial(root, task, method, repeat, policy, rg, include_output))
    return {
        "name": name,
        "corpus": corpus,
        "index": index_metrics,
        "tasks": [asdict(task) for task in tasks],
        "trials": trials,
        "summary": _summary(trials, methods),
    }


def _positive(value: str) -> int:
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return result


def _print_summary(report: dict) -> None:
    for scenario in report["scenarios"]:
        corpus, index = scenario["corpus"], scenario["index"]
        print(f"\n{scenario['name']} ({corpus['files']} docs, {corpus['bytes']:,} bytes)")
        print(f"  Index: {index['elapsed_ms']:.0f} ms, {index['size_bytes']:,} bytes")
        if index["error"]:
            print(f"  Index error: {index['error']}")
        print(f"  {'Method':<12} {'Success':>9} {'Errors':>7} {'Tokens':>10} {'Calls':>7} {'Median ms':>10}")
        for method, metrics in scenario["summary"].items():
            success = f"{metrics['successes']}/{metrics['trials']}"
            print(f"  {method:<12} {success:>9} {metrics['errors']:>7} {metrics['output_tokens']:>10,} "
                  f"{metrics['calls']:>7} {metrics['median_elapsed_ms']:>10.1f}")
        for method in scenario["summary"]:
            failed = sorted({trial["task_id"] for trial in scenario["trials"]
                             if trial["method"] == method and (not trial["success"] or trial["error"])})
            if failed:
                print(f"  {method} misses/errors: {', '.join(failed)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "both"), help="Generated corpus (default: both)")
    parser.add_argument("--corpus", type=Path, help="Custom Markdown corpus, copied to a temporary directory")
    parser.add_argument("--tasks", type=Path, help="Custom JSON task manifest (id, query, gold)")
    parser.add_argument("--hits", type=_positive, default=5, help="Maximum discovery hits (default: 5)")
    parser.add_argument("--reads", type=_positive, default=3, help="Maximum follow-up reads (default: 3)")
    parser.add_argument("--window-lines", type=_positive, default=80, help="rg read window size (default: 80)")
    parser.add_argument("--show-tokens", type=_positive, default=800, help="pctx show budget (default: 800)")
    parser.add_argument("--repeats", type=_positive, default=1, help="Repeats per task and method (default: 1)")
    parser.add_argument("--pctx-format", choices=("text", "json", "both"), default="both")
    parser.add_argument("--json", action="store_true", help="Print complete machine-readable results")
    parser.add_argument("--include-output", action="store_true", help="Include each call's visible output in JSON")
    args = parser.parse_args(argv)
    if bool(args.corpus) != bool(args.tasks):
        parser.error("--corpus and --tasks must be provided together")
    if args.corpus and args.scenario:
        parser.error("--scenario cannot be combined with --corpus")
    if args.reads > args.hits:
        parser.error("--reads must be less than or equal to --hits")
    if args.corpus and not args.corpus.is_dir():
        parser.error("--corpus must be a directory")
    rg = shutil.which("rg")
    if not rg:
        parser.error("Ripgrep (rg) must be available on PATH")
    try:
        custom_tasks = _load_tasks(args.tasks) if args.tasks else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    formats = ["text", "json"] if args.pctx_format == "both" else [args.pctx_format]
    methods = [*(f"pctx-{mode}" for mode in formats), "rg"]
    policy = Policy(args.hits, args.reads, args.window_lines, args.show_tokens)
    version = _command(REPO, "rg-version", [rg, "--version"])
    pctx_source = REPO / "src" / "pctx"
    report = {
        "schema_version": 1,
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "sqlite": sqlite3.sqlite_version, "rg": version.stdout.splitlines()[0] if version.stdout else None,
                        "pctx_source_sha256": _file_info(pctx_source, sorted(pctx_source.glob("*.py")))["sha256"]},
        "policy": asdict(policy),
        "repeats": args.repeats,
        "scenarios": [],
    }
    scenarios = ("custom",) if args.corpus else SCENARIOS if args.scenario in (None, "both") else (args.scenario,)
    for name in scenarios:
        with tempfile.TemporaryDirectory(prefix="pctx-benchmark-") as directory:
            root = Path(directory)
            if args.corpus:
                _copy_corpus(args.corpus.resolve(), root)
                tasks = custom_tasks
            else:
                tasks = generate_corpus(root, name)
            report["scenarios"].append(benchmark(root, name, tasks, policy, methods, args.repeats, rg, args.include_output))

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_summary(report)
    return int(any(scenario["index"]["error"] or any(trial["error"] for trial in scenario["trials"])
                   for scenario in report["scenarios"]))


if __name__ == "__main__":
    sys.exit(main())
