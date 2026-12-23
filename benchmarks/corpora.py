"""Deterministic sample corpora and gold strings for the retrieval benchmark."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Task:
    id: str
    query: str
    gold: str


LARGE_TASKS = (
    Task("release", "0.100.0", "The default retry delay changed to 250 milliseconds."),
    Task("mount", "app.mount", "Mounted applications receive the remaining request path."),
    Task("entrypoint", "main.py", "The launcher sets SERVICE_MODE to production."),
    Task("rotation", "key rotation", "Keep the previous signing key active for 48 hours."),
)

SMALL_TASKS = (
    Task("cors", "enable CORS", "Set allowed_origins to the frontend's exact origin."),
    Task("background", "background task", "The worker starts after the response has been sent."),
    Task("serialization", "exclude unset", "Fields never provided by the caller are omitted."),
    Task("static", "static files", "The public directory is mounted at /assets."),
    Task("middleware", "add middleware", "Register the tracing middleware before authentication."),
)


def _write(root: Path, relative_path: str, text: str) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _paragraphs(topic: str, count: int) -> str:
    """Supply surrounding material with predictable length and no random state."""
    templates = (
        "Review option {n} for {topic} before deploying the service to a shared environment.",
        "Example {n} for {topic} uses a development profile with representative sample data.",
        "During validation of {topic}, record the result of check {n} in the operational log.",
        "The configuration notes for {topic} include scenario {n} and its recovery procedure.",
    )
    return "\n\n".join(
        templates[n % len(templates)].format(n=n + 1, topic=topic)
        for n in range(count)
    ) + "\n\n"


def _large_corpus(root: Path) -> tuple[Task, ...]:
    releases = ["# Service release notes\n\nChanges by version.\n\n"]
    for minor in range(1, 321):
        version = f"0.{minor}.0"
        releases.append(f"## {version} {{#release-{minor}}}\n\n")
        releases.append(_paragraphs(f"release {minor}", 4))
        if version == LARGE_TASKS[0].query:
            releases.append(LARGE_TASKS[0].gold + "\n\n")
        releases.append(_paragraphs(f"maintenance update {minor}", 14))
    _write(root, "release-notes.md", "".join(releases))

    reference = ["# Integration reference\n\nIntegration settings and examples.\n\n"]
    # Related mentions in other sections create competing discovery hits.
    mentions = {
        25: "An example of app.mount appears in the migration guide.",
        36: "The tutorial uses main.py to demonstrate the sample application.",
        72: "Scheduled key rotation can be observed in the audit log.",
        190: "A sample app.mount call can be added to an integration test.",
        230: "The testing harness imports main.py from the sample package.",
    }
    targets = {87: LARGE_TASKS[1], 142: LARGE_TASKS[2], 211: LARGE_TASKS[3]}
    for number in range(1, 261):
        task = targets.get(number)
        title = task.query if task else f"Integration option {number}"
        reference.append(f"## {title} {{#option-{number}}}\n\n")
        if number in mentions:
            reference.append(mentions[number] + "\n\n")
        reference.append(_paragraphs(f"integration option {number}", 5))
        if task:
            reference.append(task.gold + "\n\n")
        reference.append(_paragraphs(f"integration example {number}", 13))
    _write(root, "integration-reference.md", "".join(reference))
    return LARGE_TASKS


def _small_corpus(root: Path) -> tuple[Task, ...]:
    targets = dict(zip((33, 18, 91, 130, 65), SMALL_TASKS))
    mentions = {
        2: "A background task can emit a diagnostic event.",
        9: "When you enable CORS, a preflight request may be required.",
        15: "The static files example is available in the sample project.",
        40: "Use the exclude unset option during the migration exercise.",
        54: "Before you enable CORS, review the deployment topology.",
        63: "The starter template can add middleware for request logging.",
        100: "The development server can also serve static files.",
        136: "A background task can be used to schedule housekeeping.",
        145: "The exclude unset flag is available to the testing client.",
        153: "Refer to the template instructions to add middleware.",
    }
    for number in range(1, 161):
        task = targets.get(number)
        title = task.query if task else f"Service guide {number}"
        parts = [f"# {title}\n\n"]
        if number in mentions:
            parts.append(mentions[number] + "\n\n")
        parts.append(_paragraphs(f"service guide {number}", 5))
        if task:
            parts.append(task.gold + "\n\n")
        for heading in ("Setup", "Examples", "Troubleshooting"):
            parts.extend((f"## {heading}\n\n", _paragraphs(f"guide {number} {heading.lower()}", 9)))
        _write(root, f"guides/guide-{number:03}.md", "".join(parts))
    return SMALL_TASKS


def generate_corpus(root: Path, scenario: str) -> tuple[Task, ...]:
    if scenario == "few-large":
        return _large_corpus(root)
    if scenario == "many-small":
        return _small_corpus(root)
    raise ValueError(f"Unknown scenario: {scenario}")
