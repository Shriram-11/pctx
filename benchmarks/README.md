# Retrieval benchmark

Run the standalone harness from the pctx checkout with Python 3.11 or later, the project's Python dependencies, and `rg` (ripgrep) on `PATH`.

```shell
python -m benchmarks.retrieval
python -m benchmarks.retrieval --repeats 3 --json
```

The default run generates two deterministic local Markdown corpora in temporary directories. `few-large` contains two long, sectioned documents with release numbers, dotted identifiers and competing search hits. `many-small` contains 160 smaller guides with a mix of direct answers and related mentions. Each scenario has a fixed set of queries and exact gold answer strings. The report includes a corpus fingerprint so runs can be compared on identical inputs. No network access is needed.

To run on another documentation corpus, supply a directory and a JSON task manifest. The harness copies visible Markdown files to a fresh temporary directory before indexing or searching. The original corpus and any existing index are preserved.

```shell
python -m benchmarks.retrieval --corpus path/to/docs --tasks path/to/tasks.json --json
```

A sample task manifest follows.

```json
[
  {
    "id": "release-lookup",
    "query": "0.100.0",
    "gold": "The default retry delay changed to 250 milliseconds."
  }
]
```

Use a query that could reasonably be supplied before finding the answer. The case-sensitive gold string should uniquely establish whether the requested answer is present in the returned material. The JSON report also records a fingerprint of the pctx source files used in the run.

## Retrieval policy

Each method gets the same query, discovery limit and maximum number of follow-up reads. The harness performs every selected read even if an earlier response contains the answer. Scoring happens after retrieval finishes.

- **pctx text and JSON.** Invoke `python -m pctx search --limit 5 <query>` from the indexed corpus. Read the first three distinct result addresses with `pctx show --depth 1 --max-tokens 800`. The JSON variant adds `--json` to both commands. Text result parsing assumes pctx's current address-and-heading layout. For custom corpora with unusual filenames or snippet layouts, select `--pctx-format json` for structured discovery.
- **rg.** Search visible Markdown files using case-insensitive literal matching with `rg -i -F -n`, sorting results by path and exposing the first five matching lines. Follow the first three uncovered hits with a bounded 80-line read centered around the match. Skip a hit when its line is already covered by an earlier window in the same file. Ripgrep and pctx both see files normally excluded by ignore rules. The literal grep query matches within a line while pctx can match across a section.

Adjust the policy using `--hits`, `--reads`, `--window-lines` and `--show-tokens`. Use `--scenario few-large` or `--scenario many-small` to run one generated scenario. `--pctx-format text` and `--pctx-format json` select one pctx output format (the `rg` baseline runs in either case). The benchmark measures this deterministic retrieval strategy and does not model an agent's ability to rephrase queries or follow additional navigation paths.

## Metrics

- Success means that a returned discovery result or read contains the exact gold string. JSON is decoded and known search highlight markers are removed before scoring so presentation syntax does not obscure an answer.
- Output tokens are estimated per call as UTF-8 bytes divided by four, rounded down with a minimum of one for non-empty output. The report counts emitted discovery and read output, including wrappers and any stderr. Ripgrep discovery output is capped at the configured hit limit.
- Tool calls include one search plus each follow-up read. Index build is recorded separately, with elapsed time and SQLite file size.
- Retrieval elapsed time is end-to-end wall time including subprocess startup, the full ripgrep scan, result parsing and file reads. The baseline's bounded reads run in the benchmark process using Python line iteration. The measurement excludes generic agent/runtime tool overhead. Repeats rotate method order but do not flush OS caches.

The readable report lists success counts, errors, total output tokens and calls, median retrieval time, and missed/errored tasks by method. `--json` prints individual trial results and call traces, including execution errors, arguments and which responses contained gold. Add `--include-output` to retain the actual responses in the JSON report for auditing. A nonzero exit status indicates an execution or parsing error. Retrieval misses are reported as unsuccessful trials.

Compare retrieval costs alongside success counts, using the same corpus fingerprint and policy. The generated corpora and fixed tasks are intended for local regression checks and controlled experiments. Real documentation corpora and representative agent tasks provide additional evidence for the roadmap's publishing gate.
