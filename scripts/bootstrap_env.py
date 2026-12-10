"""Create a private local .env with generated secrets; never overwrite an existing file."""

import argparse
import os
import secrets
from pathlib import Path


def bootstrap(project_dir: Path) -> bool:
    project_dir = project_dir.resolve()
    target = project_dir / ".env"
    if target.exists():
        return False
    database_password = secrets.token_hex(32)
    replacements = {
        "BOT_TOKEN": "",
        "ADMIN_TELEGRAM_ID": "0",
        "ADMIN_API_KEY": secrets.token_hex(32),
        "POSTGRES_PASSWORD": database_password,
        "DATABASE_URL": f"postgresql+asyncpg://jobradar:{database_password}@db:5432/jobradar",
    }
    lines = []
    for line in (project_dir / ".env.example").read_text(encoding="utf-8").splitlines():
        key, separator, _ = line.partition("=")
        lines.append(f"{key}={replacements[key]}" if separator and key in replacements else line)
    # Exclusive creation avoids overwriting credentials if setup runs twice or concurrently.
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write("\n".join(lines) + "\n")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        created = bootstrap(args.project_dir)
    except OSError as exc:
        print(f"Environment setup failed ({type(exc).__name__}); no secrets were printed.")
        return 1
    print(
        "Created .env with generated database/API secrets."
        if created
        else ("Existing .env preserved; no settings were changed.")
    )
    print(
        "Add BOT_TOKEN, ADMIN_TELEGRAM_ID and authorized HeadHunter access before enabling worker."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
