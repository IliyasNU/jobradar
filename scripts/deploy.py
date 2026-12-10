"""Controlled JobRadar Docker deployment. Uses Python's standard library only."""

import argparse
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

Runner = Callable[..., Any]


class DeploymentError(Exception):
    """Safe operator-facing error; contains no environment values."""


def environment(project_dir: Path, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read the generated single-line dotenv format without adding a host dependency."""
    values = {}
    try:
        lines = (project_dir / ".env").read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        raise DeploymentError(
            "Missing/unreadable .env; run scripts/bootstrap_env.py first."
        ) from None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(.*)", line)
        if not match:
            raise DeploymentError("Invalid .env line; use one KEY=value assignment per line.")
        key, value = match.groups()
        if value.startswith(('"', "'")):
            quote = value[0]
            closing = value.find(quote, 1)
            suffix = value[closing + 1 :].strip() if closing >= 0 else ""
            if closing < 0 or (suffix and not suffix.startswith("#")):
                raise DeploymentError("Invalid quoted .env value.")
            value = value[1:closing]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    # App env_file values are not overridden by same-name host variables. The DB
    # password, however, is explicitly interpolated into the db service by Compose.
    host_environment = os.environ if overrides is None else overrides
    if "POSTGRES_PASSWORD" in host_environment:
        values["POSTGRES_PASSWORD"] = host_environment["POSTGRES_PASSWORD"]
    return values


def placeholder(value: str) -> bool:
    normalized = value.lower()
    return not value or any(
        part in normalized
        for part in (
            "replace_with",
            "your_",
            "token_from",
            "changeme",
            "example.com",
        )
    )


def validate(values: Mapping[str, str], with_worker: bool) -> None:
    if any(
        "$" in values.get(key, "")
        for key in (
            "ADMIN_API_KEY",
            "POSTGRES_PASSWORD",
            "DATABASE_URL",
            "BOT_TOKEN",
            "ADMIN_TELEGRAM_ID",
        )
    ):
        raise DeploymentError("Use literal credential values in .env, not variable interpolation.")
    key = values.get("ADMIN_API_KEY", "")
    if placeholder(key) or len(key) < 32:
        raise DeploymentError("ADMIN_API_KEY must be a unique secret of at least 32 characters.")
    password = values.get("POSTGRES_PASSWORD", "")
    if placeholder(password) or len(password) < 16:
        raise DeploymentError(
            "POSTGRES_PASSWORD must be a unique secret of at least 16 characters."
        )
    try:
        database = urlsplit(values.get("DATABASE_URL", ""))
        database_valid = (
            database.scheme == "postgresql+asyncpg"
            and database.hostname == "db"
            and database.username == "jobradar"
            and database.path == "/jobradar"
            and database.port in (None, 5432)
            and unquote(database.password or "") == password
        )
    except ValueError:
        database_valid = False
    if not database_valid:
        raise DeploymentError(
            "DATABASE_URL must point to Compose db:5432/jobradar as jobradar "
            "with the same password as POSTGRES_PASSWORD."
        )
    if with_worker:
        token, admin_id = values.get("BOT_TOKEN", ""), values.get("ADMIN_TELEGRAM_ID", "")
        if placeholder(token) or not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{20,}", token):
            raise DeploymentError("Set a valid BOT_TOKEN before using --with-worker.")
        if not admin_id.isdigit() or not 0 < int(admin_id) < 2**63:
            raise DeploymentError("Set a positive numeric ADMIN_TELEGRAM_ID before --with-worker.")


def deploy(
    project_dir: Path,
    *,
    with_worker: bool = False,
    skip_build: bool = False,
    update: bool = False,
    wait_timeout: int = 180,
    runner: Runner = subprocess.run,
    overrides: Mapping[str, str] | None = None,
) -> None:
    project_dir = project_dir.resolve()
    if not (project_dir / "compose.yaml").is_file():
        raise DeploymentError("Project directory does not contain compose.yaml.")
    validate(environment(project_dir, overrides), with_worker)
    compose = [
        "docker",
        "compose",
        "--project-name",
        "jobradar",
        "--project-directory",
        str(project_dir),
        "--file",
        str(project_dir / "compose.yaml"),
        "--env-file",
        str(project_dir / ".env"),
    ]

    def execute(label: str, arguments: list[str], capture: bool = False) -> None:
        print(label, flush=True)
        try:
            runner(
                compose + arguments, cwd=project_dir, check=True, capture_output=capture, text=True
            )
        except subprocess.CalledProcessError:
            # In particular never print config output: it can contain resolved secrets.
            raise DeploymentError(f"{label} failed; deployment stopped.") from None
        except OSError:
            raise DeploymentError(
                "Docker command could not be started; check Docker installation."
            ) from None

    execute("Validating Compose configuration", ["config", "--quiet"], capture=True)
    if not skip_build:
        execute("Building application images", ["build"])
    if update:
        # Build first: a failed image build must not take a running installation offline.
        execute("Stopping this JobRadar application's processes", ["stop", "api", "worker"])
    execute(
        "Starting PostgreSQL", ["up", "-d", "--wait", "--wait-timeout", str(wait_timeout), "db"]
    )
    execute("Applying database migrations", ["run", "--rm", "migrate"])
    services = ["api", "worker"] if with_worker else ["api"]
    execute(
        "Starting and checking application services",
        [
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            str(wait_timeout),
            *services,
        ],
    )
    port = environment(project_dir, overrides).get("API_PORT", "8000")
    print(f"Deployment checks passed. API is bound to 127.0.0.1:{port}.", flush=True)
    if not with_worker:
        print(
            "Worker was not started. Configure Telegram, then deploy with --with-worker.",
            flush=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--with-worker", action="store_true", help="Start Telegram and scheduler")
    parser.add_argument("--skip-build", action="store_true", help="Use already built local images")
    parser.add_argument(
        "--update", action="store_true", help="Stop app processes before migrations"
    )
    parser.add_argument("--wait-timeout", type=int, default=180)
    args = parser.parse_args()
    if args.wait_timeout < 1:
        parser.error("--wait-timeout must be positive")
    try:
        deploy(
            args.project_dir,
            with_worker=args.with_worker,
            skip_build=args.skip_build,
            update=args.update,
            wait_timeout=args.wait_timeout,
        )
    except DeploymentError as exc:
        print(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
