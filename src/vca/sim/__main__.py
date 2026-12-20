"""vca-sim: run the simulated fabric as one background process (run/pids/sim.pid).

`up` starts it and waits until run/sim/fabric.json exists; point the tools at it with
VCA_SIM=run/sim/fabric.json. `down` stops it. `serve` runs it in the foreground.
"""

import signal
import threading
from pathlib import Path

import typer

from vca.sim import fabric

app = typer.Typer(add_completion=False, no_args_is_help=True)


@app.command()
def serve() -> None:
    """Serve the simulated fabric until SIGTERM or Ctrl-C."""
    root = Path.cwd()
    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    running = fabric.start(root, root / "run" / "sim")
    try:
        done.wait()
    finally:
        running.stop()


@app.command()
def up() -> None:
    """Start the simulator in the background and wait until it serves."""
    try:
        target, started = fabric.up(Path.cwd())
    except fabric.SimUnavailable as e:
        typer.echo(f"vca-sim: {e}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"{'simulator up' if started else 'already running'}: VCA_SIM={target}")


@app.command()
def down() -> None:
    """Stop the simulator up started."""
    fabric.down(Path.cwd())
    typer.echo("simulator down")


if __name__ == "__main__":
    app()
