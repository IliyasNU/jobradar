"""Update the JobRadar VPS from this checkout over SSH, with backup, checks and rollback.

Run from the project folder on the owner's computer (Windows PowerShell or any shell):

    python scripts/vps_update.py --key PATH_TO_PRIVATE_KEY            # update
    python scripts/vps_update.py --key PATH_TO_PRIVATE_KEY --check    # read-only state

Only tracked source files are packed: never .env, Telegram sessions, dumps or keys. On the VPS
scripts/vps_update_remote.sh backs up the database and .env and builds the new image with COPY
layers (no network). It then migrates, restarts with health checks and waits for the real
startup collection. It prints a report without secrets and rolls back if deployment fails.
Requires only the OpenSSH client (ssh), which is built into Windows 10/11.
"""

import argparse
import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = [
    "src",
    "config",
    "scripts",
    "migrations",
    "docs",
    "alembic.ini",
    "compose.yaml",
    "pyproject.toml",
    "uv.lock",
    ".env.example",
    "Dockerfile",
    "README.md",
]
FORBIDDEN_NAMES = {".env", "id_rsa", "id_ed25519"}
FORBIDDEN_SUFFIXES = (".session", ".session-journal", ".dump", ".sql", ".pem", ".key")
REQUIRED = [
    "src/jobradar/providers/feeds.py",
    "src/jobradar/quality.py",
    "migrations/versions/c4e2a9f1b7d3_source_quality.py",
    "scripts/vps_update_remote.sh",
    "src/jobradar/web.py",
    "src/jobradar/static/app.js",
]


def excluded(path: Path) -> bool:
    return "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo")


def secret_like(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in FORBIDDEN_NAMES
        or (name.startswith(".env") and name != ".env.example")
        or name.endswith(FORBIDDEN_SUFFIXES)
        or "ed25519" in name
    )


def build_archive(destination: Path) -> int:
    for required in REQUIRED:
        if not (ROOT / required).is_file():
            raise SystemExit(f"Missing {required}: check out the updated branch first.")
    files: list[Path] = []
    for item in INCLUDE:
        path = ROOT / item
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(p for p in sorted(path.rglob("*")) if p.is_file() and not excluded(p))
    for path in files:
        if secret_like(path):
            raise SystemExit(f"Refusing to upload a secret-like file: {path.relative_to(ROOT)}")

    with tarfile.open(destination, "w:gz") as archive:
        for path in files:
            # Git on Windows may check files out with CRLF; the server needs LF (bash, uv.lock).
            data = path.read_bytes().replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(path.relative_to(ROOT).as_posix())
            info.size, info.mtime = len(data), int(path.stat().st_mtime)
            info.mode = 0o755 if path.suffix == ".sh" else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            archive.addfile(info, io.BytesIO(data))
    return len(files)


def ssh_base(args: argparse.Namespace) -> list[str]:
    return [
        "-i",
        str(args.key),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"StrictHostKeyChecking={'accept-new' if args.accept_new_host_key else 'yes'}",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "ServerAliveInterval=30",
    ]


def upload(args: argparse.Namespace, data: bytes, remote_path: str) -> None:
    """Write bytes to a fixed /tmp path over plain ssh stdin (no scp/SFTP dependency).

    The server verifies the SHA-256 so a truncated transfer never reaches the update step.
    """
    digest = hashlib.sha256(data).hexdigest()
    command = (
        f"umask 077 && cat > {remote_path} && "
        f"printf '%s  %s\\n' {digest} {remote_path} | sha256sum -c --status "
        f"|| {{ rm -f {remote_path}; echo 'Upload checksum mismatch' >&2; exit 1; }}"
    )
    subprocess.run(["ssh", *ssh_base(args), args.host, command], input=data, check=True)


def run_remote(args: argparse.Namespace, stamp: str, archive: str, mode: str, log) -> int:
    remote_script = f"/tmp/jobradar-update-{stamp}.sh"
    script = (ROOT / "scripts/vps_update_remote.sh").read_bytes().replace(b"\r\n", b"\n")
    upload(args, script, remote_script)
    # -n: the remote script must not share stdin with docker commands it runs.
    command = [
        "ssh",
        "-n",
        *ssh_base(args),
        args.host,
        "bash",
        remote_script,
        stamp,
        args.app_dir,
        archive,
        mode,
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for raw in io.TextIOWrapper(process.stdout, encoding="utf-8", errors="replace"):
        sys.stdout.write(raw)
        sys.stdout.flush()
        log.write(raw)
    return process.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--key", type=Path, required=True, help="Private SSH key for the VPS")
    parser.add_argument("--host", default="root@167.71.138.155")
    parser.add_argument("--app-dir", default="/opt/jobradar")
    parser.add_argument("--check", action="store_true", help="Only print current state")
    parser.add_argument(
        "--accept-new-host-key",
        action="store_true",
        help="Trust the server key on first connection if it is not yet in known_hosts",
    )
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if shutil.which("ssh") is None:
        raise SystemExit("ssh not found: install/enable the OpenSSH client.")
    if not args.key.is_file():
        raise SystemExit("SSH key file not found.")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    log_path = ROOT / f"vps-update-{stamp}.log"
    with open(log_path, "w", encoding="utf-8") as log:
        try:
            if args.check:
                code = run_remote(args, stamp, "-", "check", log)
            else:
                remote_archive = f"/tmp/jobradar-update-{stamp}.tar.gz"
                with tempfile.TemporaryDirectory() as folder:
                    local_archive = Path(folder) / "jobradar-update.tar.gz"
                    count = build_archive(local_archive)
                    print(f"Packed {count} source files (no .env, sessions, dumps or keys).")
                    upload(args, local_archive.read_bytes(), remote_archive)
                code = run_remote(args, stamp, remote_archive, "update", log)
        except subprocess.CalledProcessError as exc:
            # Connection or upload failed before the remote script started: nothing changed.
            print(f"\nSSH failed (exit {exc.returncode}) before the update started.")
            print("Nothing on the server was changed.")
            print("Check the key path, network, and the host key prompt (--accept-new-host-key).")
            code = exc.returncode or 1
    print(f"\nExit code {code}. Full log (no secrets): {log_path.name}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
