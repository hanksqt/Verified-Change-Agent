"""vca-report build: the corpus results as the generated section of docs/results.md and as
run/report/index.html, one file with no external reference.

By default the newest run of each backend (lab, then sim) under run/corpus/ goes side by side. A
run from before runs named their backend is left out unless chosen with --run.
"""

import html
import io
import json
import platform
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Annotated

import typer
import yaml

from vca.corpus import model, scorer
from vca.corpus.cli import RUNS, SCENARIOS

RESULTS = Path("docs") / "results.md"
PAGE = Path("run") / "report" / "index.html"
USAGE = Path("run") / "usage.jsonl"
BACKENDS = ("lab", "sim")
TIMINGS = ("intent_to_plan", "plan_to_approval", "apply_to_verdict", "verdict_to_confirm")
PACKAGES = ("verified-change-agent", "a2a-sdk", "mcp", "anthropic", "grpcio", "pydantic")
NOTE = "The simulator proves the workflow logic, not EVPN: only lab runs exercise the fabric."

Table = tuple[str, list[str], list[list[str]]]  # title, header, rows

app = typer.Typer(add_completion=False, no_args_is_help=True)


class ReportError(RuntimeError):
    pass


@dataclass(frozen=True)
class Run:
    path: Path
    backend: str | None
    metrics: dict

    @property
    def label(self) -> str:
        return f"{self.backend or 'run'} {self.path.name}"


def _json(path: Path):
    try:
        return json.loads(path.read_text())
    except OSError, ValueError:
        return None


def load_run(path: Path) -> Run:
    metrics = _json(Path(path) / "metrics.json")
    if not isinstance(metrics, dict):
        raise ReportError(f"{path} has no readable metrics.json")
    return Run(Path(path), metrics.get("backend"), metrics)


def newest_runs(root: Path) -> list[Run]:
    folder = root / RUNS
    found: dict[str, Run] = {}
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:  # UTC names: oldest first
        metrics = _json(path / "metrics.json")
        if isinstance(metrics, dict) and metrics.get("backend") in BACKENDS:
            found[metrics["backend"]] = Run(path, metrics["backend"], metrics)
    if not found:
        raise ReportError("no corpus run under run/corpus names its backend: run vca-corpus run")
    return [found[b] for b in BACKENDS if b in found]


def _cell(scenario: model.Scenario, run: Run) -> str:
    path = run.path / f"{scenario.id}.json"
    if not path.exists():
        return "not run"
    found = scorer.score(scenario, _json(path))
    return "PASS" if found.passed else "FAIL: " + "; ".join(found.problems)


def matrix(scenarios: list[model.Scenario], runs: list[Run]) -> Table:
    header = ["Scenario", "Title", "Expected", *(r.label for r in runs)]
    rows = [[s.id, s.title, str(s.expect.final_state), *(_cell(s, r) for r in runs)]
            for s in scenarios]  # fmt: skip
    return "Scenarios", header, rows


def timings(run: Run) -> Table | None:
    found = run.metrics.get("timings") or {}
    if not found:
        return None
    rows = [[sid, *(f"{t[k]:.3f}" if isinstance(t.get(k), int | float) else "" for k in TIMINGS)]
            for sid, t in sorted(found.items())]  # fmt: skip
    header = ["Scenario", *(k.replace("_", " ") for k in TIMINGS)]
    return f"Timings in seconds, {run.label}", header, rows


def drain(runs: list[Run]) -> Table | None:
    rows = []
    for run in runs:
        found = run.metrics.get("drain") or {}
        sent, received, lost = (int(found.get(k, 0)) for k in ("sent", "received", "lost"))
        if sent:
            rows.append(
                [run.label, str(sent), str(received), str(lost), f"{100 * lost / sent:.2f} %"]
            )
    if not rows:
        return None
    header = ["Run", "Sent", "Received", "Lost", "Loss"]
    return "Drain (S06): h1 to h2 every 100 ms while spine1 drains", header, rows


def claude(root: Path) -> list[Table]:
    """Tokens per model and purpose from run/usage.jsonl, and what became of the changes the
    Claude brain planned; nothing when Claude never ran."""
    from vca.agents.change import records

    path = root / USAGE
    sums: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for line in path.read_text().splitlines() if path.is_file() else []:
        used = _json_line(line)
        if used is None:
            continue
        found = sums[(str(used.get("model")), str(used.get("purpose")))]
        found[0] += 1
        found[1] += int(used.get("input_tokens") or 0)
        found[2] += int(used.get("output_tokens") or 0)
    if not sums:
        return [("Claude", ["Note"], [["No Claude runs recorded."]])]
    usage = [[m, p, *(str(n) for n in counts)] for (m, p), counts in sorted(sums.items())]
    states = Counter(str(r.state) for r in records.all_records(root) if r.brain == "claude")
    return [
        ("Claude usage", ["Model", "Purpose", "Calls", "Input tokens", "Output tokens"], usage),
        ("Changes the Claude brain planned, by final state", ["State", "Changes"],
         [[s, str(n)] for s, n in sorted(states.items())]),
    ]  # fmt: skip


def _json_line(line: str) -> dict | None:
    try:
        found = json.loads(line)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def versions(root: Path) -> Table:
    fabric = yaml.safe_load((root / "sot" / "fabric.yaml").read_text())
    images = sorted({(d["kind"], d["image"]) for d in fabric["devices"].values()})
    rows = [["python", platform.python_version()], *([k, i] for k, i in images),
            *([p, metadata.version(p)] for p in PACKAGES)]  # fmt: skip
    return "Versions", ["Component", "Version"], rows


def medians(runs: list[Run]) -> Table | None:
    """One row per run: the median of each timing over its confirmed changes."""
    rows = []
    for run in runs:
        found = [t for t in (run.metrics.get("timings") or {}).values() if isinstance(t, dict)]
        values = [[t[k] for t in found if isinstance(t.get(k), int | float)] for k in TIMINGS]
        if found:
            rows.append([run.label, *(f"{statistics.median(v):.1f}" if v else "" for v in values)])
    header = ["Run", *(k.replace("_", " ") for k in TIMINGS)]
    return ("Median timings of the confirmed changes, in seconds", header, rows) if rows else None


def tables(root: Path, runs: list[Run]) -> list[Table]:
    """docs/results.md and the HTML page: everything, timings per scenario."""
    scenarios = model.load_all(root / SCENARIOS)
    found = [matrix(scenarios, runs), *(t for r in runs if (t := timings(r))), drain(runs),
             *claude(root), versions(root)]  # fmt: skip
    return [t for t in found if t]


def short_tables(root: Path, runs: list[Run]) -> list[Table]:
    """The README: the matrix, median timings, drain and versions."""
    found = [matrix(model.load_all(root / SCENARIOS), runs), medians(runs), drain(runs),
             versions(root)]  # fmt: skip
    return [t for t in found if t]


def _md(value: str) -> str:
    return html.escape(value, quote=False).replace("|", "\\|").replace("\n", " ")


def markdown(runs: list[Run], found: list[Table], heading: bool = True) -> str:
    lines = ["## Corpus results", ""] if heading else []
    lines += [f"From {', '.join(f'`{r.label}`' for r in runs)}. {NOTE}", ""]
    for title, header, rows in found:
        lines += [f"### {title}", "", "| " + " | ".join(map(_md, header)) + " |",
                  "|" + "---|" * len(header)]  # fmt: skip
        lines += ["| " + " | ".join(map(_md, row)) + " |" for row in rows]
        lines.append("")
    return "\n".join(lines)


def markers(name: str) -> tuple[str, str]:
    """The lines around a generated block; everything between them is rewritten."""
    return (f"<!-- vca-report:{name} start: generated by vca-report, do not edit by hand -->",
            f"<!-- vca-report:{name} end -->")  # fmt: skip


def splice(doc: str, name: str, body: str) -> str:
    """Put `body` between the markers of block `name`, or the whole block at the end of `doc` when
    it has none; the rest of `doc` stays as it is."""
    start, end = markers(name)
    block = f"{start}\n{body.strip(chr(10))}\n{end}"
    at = doc.find(start)
    until = doc.find(end, at) if at >= 0 else -1
    if until >= 0:
        return doc[:at] + block + doc[until + len(end) :]
    if at >= 0:  # appending now would make the next run replace everything up to the new block
        raise ReportError(f"block {name}: its start marker has no end marker after it; add {end}")
    return (doc.rstrip("\n") + "\n\n" if doc.strip() else "") + block + "\n"


def page(runs: list[Run], found: list[Table]) -> str:
    esc = html.escape
    parts = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
             "<title>VCA corpus results</title>", f"<style>{CSS}</style></head><body>",
             "<h1>VCA corpus results</h1>",
             f"<p>From {esc(', '.join(r.label for r in runs))}. {esc(NOTE)}</p>"]  # fmt: skip
    for title, header, rows in found:
        parts.append(f"<h2>{esc(title)}</h2><table><thead><tr>")
        parts += [f"<th>{esc(h)}</th>" for h in header]
        parts.append("</tr></thead><tbody>")
        for row in rows:
            cells = (f'<td class="{_tone(c)}">{esc(c)}</td>' for c in row)
            parts.append("<tr>" + "".join(cells) + "</tr>")
        parts.append("</tbody></table>")
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


def _tone(cell: str) -> str:
    return "pass" if cell == "PASS" else "fail" if cell.startswith("FAIL") else ""


CSS = (
    "body{font-family:system-ui,sans-serif;margin:2rem;max-width:72rem;color:#1b1b1b}"
    "table{border-collapse:collapse;margin-bottom:1.5rem}"
    "th,td{border:1px solid #c8c8c8;padding:.3rem .6rem;text-align:left;vertical-align:top}"
    "th{background:#f0f0f0}.pass{color:#0a6b2d}.fail{color:#a51d1d}"
)


def build(root: Path, runs: list[Path] | None = None) -> list[Path]:
    """Write the results blocks of docs/results.md and README.md, and run/report/index.html.
    Returns the files written: README.md only when it has the results markers."""
    root = Path(root)
    chosen = [load_run(p) for p in runs] if runs else newest_runs(root)
    found = tables(root, chosen)
    results = root / RESULTS
    doc = results.read_text() if results.exists() else "# Results\n"
    results.parent.mkdir(parents=True, exist_ok=True)
    results.write_text(splice(doc, "results", markdown(chosen, found)))
    written = [results]
    readme = root / "README.md"  # only where it asks for the block: never appended to the end
    if readme.exists() and markers("results")[0] in (text := readme.read_text()):
        short = markdown(chosen, short_tables(root, chosen), heading=False)
        readme.write_text(splice(text, "results", short))
        written.append(readme)
    out = root / PAGE
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(chosen, found))
    return [*written, out]


@app.callback()
def main() -> None:
    """The corpus results as a report."""


@app.command("docs")
def docs_cmd() -> None:
    """Rewrite the blocks of README.md and docs/architecture.md that come from the code."""
    from vca.report import docs

    root = Path.cwd()
    changed = docs.write(root)
    typer.echo(", ".join(str(p.relative_to(root)) for p in changed) or "docs already up to date")


IMAGE = Path("docs") / "img" / "demo.svg"
SHOWN = (("S03", "D1: approved, checked, confirmed"), ("S01", "D3: valid but wrong, rolled back"))


def _svg_format() -> str:
    """rich's SVG template without its web fonts and its link: the image loads nothing."""
    from rich.console import CONSOLE_SVG_FORMAT

    found = re.sub(r"\s*@font-face \{\{.*?\}\}", "", CONSOLE_SVG_FORMAT, flags=re.DOTALL)
    return re.sub(r"\s*<!-- Generated with Rich [^>]*-->", "", found)


def image(root: Path, run: Run | Path | None = None) -> Path:
    """docs/img/demo.svg: `vca show` of S03 (D1) beside S01 (D3), from a lab run (the newest by
    default)."""
    from rich.columns import Columns
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text

    from vca.agents.change.records import ChangeRecord
    from vca.cli.vca import show_lines

    root = Path(root)
    if run is None:
        run = next((r for r in newest_runs(root) if r.backend == "lab"), None)
        if run is None:
            raise ReportError("no lab run under run/corpus: run make corpus")
    run = run if isinstance(run, Run) else load_run(run)
    panels = []
    for sid, caption in SHOWN:
        found = _json(run.path / f"{sid}.json")
        if not isinstance(found, dict) or not isinstance(found.get("record"), dict):
            raise ReportError(f"{run.path.name} has no {sid} change record")
        record = ChangeRecord.model_validate(found["record"])
        panels.append(Panel(Text("\n".join(show_lines(record))), title=caption, width=80))
    console = Console(record=True, width=161, file=io.StringIO(), color_system="truecolor")
    console.print(Columns(panels))
    out = root / IMAGE
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(console.export_svg(title="vca show", code_format=_svg_format()))
    return out


@app.command("links")
def links_cmd() -> None:
    """Check that every relative link in README.md and docs/*.md points at a file that exists."""
    from vca.report import links

    root = Path.cwd()
    found = links.broken(root)
    for problem in found:
        typer.echo(problem, err=True)
    if found:
        raise typer.Exit(1)
    typer.echo(f"{len(links.documents(root))} documents, every relative link resolves")


@app.command("image")
def image_cmd(
    run: Annotated[
        Path | None, typer.Option(help="A lab run folder; the newest by default.")
    ] = None,
) -> None:
    """Draw docs/img/demo.svg from a lab run's S03 and S01 change records."""
    root = Path.cwd()
    try:
        out = image(root, run)
    except ReportError as e:
        typer.echo(f"vca-report: {e}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"wrote {out.relative_to(root)}")


RUN_HELP = "A run folder; repeat for several. The newest run of each backend by default."


@app.command("build")
def build_cmd(run: Annotated[list[Path] | None, typer.Option(help=RUN_HELP)] = None) -> None:
    """Write the results blocks of docs/results.md and README.md, and run/report/index.html."""
    root = Path.cwd()
    try:
        written = build(root, run)
    except (ReportError, model.ScenarioError) as e:
        typer.echo(f"vca-report: {e}", err=True)
        raise typer.Exit(1) from None
    names = [str(p.relative_to(root)) for p in written]
    typer.echo(f"wrote {', '.join(names[:-1])} and {names[-1]}")
