"""vca-lab: lab secrets and startup configs (Sections 3.5 and 3.14). Run from the repo root."""

import os
import secrets
import string
from collections.abc import Callable
from pathlib import Path

import typer

from vca import sot
from vca.render.baseline import render_startup

app = typer.Typer(no_args_is_help=True, add_completion=False)

ALPHABET = string.ascii_letters + string.digits


class LabError(RuntimeError):
    """A lab command cannot run; the message says what to do."""


def _password() -> str:
    # Letters and digits only, so the SR Linux CLI never needs quoting (render/baseline.py).
    return "".join(secrets.choice(ALPHABET) for _ in range(24))


def _generators(baseline: dict) -> dict[str, Callable[[], str]]:
    gens: dict[str, Callable[[], str]] = {
        u["secret"]: _password for u in baseline["users"].values()
    }
    gens["approval_key"] = lambda: secrets.token_hex(32)
    return gens


def ensure_secrets(root: Path) -> list[str]:
    """Create every missing secret file (mode 600) and return their names. Never overwrites."""
    loaded = sot.load(root)
    folder = root / ".secrets"
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    created = []
    for name, generate in _generators(loaded.baseline).items():
        try:
            fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as f:
            f.write(generate())
        created.append(name)
    return created


def _read_passwords(root: Path, baseline: dict) -> dict[str, str]:
    passwords = {}
    for user, spec in baseline["users"].items():
        path = root / ".secrets" / spec["secret"]
        if not path.is_file():
            raise LabError(f"missing .secrets/{spec['secret']}: run make secrets first")
        passwords[user] = path.read_text().strip()
    return passwords


def _write_private_or_public(path: Path, text: str, private: bool) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.chmod(0o600 if private else 0o644)
    tmp.replace(path)


def write_startup(root: Path) -> list[Path]:
    """Render run/startup/ from the source of truth and secrets. Password files get mode 600."""
    loaded = sot.load(root)
    passwords = _read_passwords(root, loaded.baseline)
    try:
        files = render_startup(loaded, passwords)
    except ValueError as e:
        raise LabError(f"{e}: fix .secrets/ or run make secrets") from e
    out = root / "run" / "startup"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = []
    for name, text in files.items():
        path = out / name
        _write_private_or_public(path, text, any(pw in text for pw in passwords.values()))
        written.append(path)
    return written


def _run(action: Callable[[], None]) -> None:
    try:
        action()
    except (LabError, sot.SotError) as e:
        typer.echo(f"vca-lab: {e}", err=True)
        raise typer.Exit(1) from e


@app.command("secrets")
def secrets_cmd() -> None:
    """Create any missing secret in .secrets/ (never overwrites)."""

    def action() -> None:
        created = ensure_secrets(Path.cwd())
        for name in created:
            typer.echo(f"created .secrets/{name}")
        if not created:
            typer.echo("all secrets exist, nothing created")

    _run(action)


@app.command("startup")
def startup_cmd() -> None:
    """Render run/startup/<node>.cli and the wan1 FRR config."""

    def action() -> None:
        for path in write_startup(Path.cwd()):
            typer.echo(f"wrote {path.relative_to(Path.cwd())}")

    _run(action)
