"""Show local service health using .env, without printing credentials."""

import json

import httpx
from dotenv import dotenv_values


def main() -> None:
    values = dotenv_values(".env")
    port = values.get("API_PORT") or "8000"
    headers = {"X-Admin-API-Key": values.get("ADMIN_API_KEY") or ""}
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", headers=headers, timeout=10
        ) as client:
            ready = client.get("/ready")
            ready.raise_for_status()
            stats, sources = client.get("/api/v1/stats"), client.get("/api/v1/sources")
            stats.raise_for_status()
            sources.raise_for_status()
        print(
            json.dumps(
                {"api": ready.json(), "stats": stats.json(), "sources": sources.json()},
                ensure_ascii=False,
                indent=2,
            )
        )
    except Exception as exc:
        raise SystemExit(f"Status check failed: {type(exc).__name__}") from None


if __name__ == "__main__":
    main()
