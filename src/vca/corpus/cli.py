"""vca-corpus: run the change scenario corpus (Appendix A) and score a run."""

import json
import logging
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from vca.corpus import model, runner, scorer

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Run the change scenario corpus (Appendix A) and score a run.")  # fmt: skip
SCENARIOS = Path("corpus") / "scenarios"
RUNS = Path("run") / "corpus"


class BackendName(StrEnum):
    lab = "lab"
    sim = "sim"


def _fail(message: str) -> None:
    typer.echo(f"vca-corpus: {message}", err=True)
    raise typer.Exit(1)


def _scenarios(root: Path) -> list[model.Scenario]:
    try:
        return model.load_all(root / SCENARIOS)
    except model.ScenarioError as e:
        _fail(str(e))
        raise  # unreachable: _fail exits


@app.command("run")
def run_cmd(
    backend: Annotated[BackendName, typer.Option(help="Where to run the scenarios.")],
    only: Annotated[list[str] | None, typer.Option(help="Run this scenario (and what it requires); "
                                                         "repeat for more.")] = None,
    profile: Annotated[str, typer.Option(help="The Containerlab profile that is up.")] = "full",
) -> None:  # fmt: skip
    """Reset the fabric, run the scenarios in order, then stop the services and reset again."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    root = Path.cwd()
    try:
        chosen = runner.select(_scenarios(root), only or [])
    except runner.RunnerError as e:
        _fail(str(e))
    out = root / RUNS / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        if backend == BackendName.sim:
            with runner.SimBackend(runner.sim_root(root), profile) as sim:
                runner.run(sim.root, sim, runner.A2aAgent(), chosen, out)
        else:
            runner.run(root, runner.LabBackend(root, profile), runner.A2aAgent(), chosen, out)
    except Exception as e:  # setup or cleanup failed; the scenario results so far are on disk
        _fail(f"the run stopped: {e}")
    typer.echo(f"results in {out.relative_to(root)}; score with: vca-corpus score")


def _newest(root: Path) -> Path:
    runs = (
        sorted(p for p in (root / RUNS).glob("*") if p.is_dir()) if (root / RUNS).exists() else []
    )
    if not runs:
        _fail("no corpus run under run/corpus: run vca-corpus run --backend lab first")
    return runs[-1]


@app.command("score")
def score_cmd(
    run: Annotated[Path | None, typer.Option(help="The run folder; the newest by default.")] = None,
    require_all: Annotated[bool, typer.Option(help="Every scenario must have a result, and "
                                                    "metrics.json the drain and timings.")] = False,
) -> None:  # fmt: skip
    """Print PASS or FAIL per scenario; exit 1 if any fails."""
    root = Path.cwd()
    corpus = _scenarios(root)
    folder = run or _newest(root)
    if not require_all:
        corpus = [s for s in corpus if (folder / f"{s.id}.json").exists()]
    scores = scorer.score_run(corpus, folder)
    for scenario, found in zip(corpus, scores, strict=True):
        said = scenario.title if found.passed else "; ".join(found.problems)
        typer.echo(f"{found.id}  {'PASS' if found.passed else 'FAIL'}  {said}")
    problems = []
    if require_all:
        try:
            metrics = json.loads((folder / "metrics.json").read_text())
        except (OSError, ValueError) as e:
            metrics, problems = {}, [f"metrics.json is unreadable: {e}"]
        confirmed = [s.id for s in corpus if s.expect.final_state == "CONFIRMED"]
        drain = any(s.action == "continuous_ping" for s in corpus)
        problems += scorer.metric_problems(metrics, confirmed, drain)
    for problem in problems:
        typer.echo(f"metrics  FAIL  {problem}")
    matched = sum(s.passed for s in scores)
    typer.echo(f"{matched} of {len(scores)} scenarios match")
    if matched != len(scores) or problems or not scores:
        raise typer.Exit(1)
