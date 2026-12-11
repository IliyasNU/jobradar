import importlib.util
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "vps_update.py"
spec = importlib.util.spec_from_file_location("vps_update", SCRIPT)
vps_update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vps_update)


def fake_project(root: Path) -> None:
    for required in vps_update.REQUIRED:
        (root / required).parent.mkdir(parents=True, exist_ok=True)
        (root / required).write_bytes(b"line one\r\nline two\r\n")
    (root / "config").mkdir()
    (root / "config" / "sources.json").write_text("{}")
    (root / "src" / "jobradar" / "__pycache__").mkdir()
    (root / "src" / "jobradar" / "__pycache__" / "x.pyc").write_bytes(b"\0")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("")
    (root / ".env").write_text("TELEGRAM_BOT_TOKEN=secret")
    (root / "pyproject.toml").write_text("[project]\n")


def test_archive_holds_only_sources_with_lf_and_modes(tmp_path, monkeypatch):
    fake_project(tmp_path)
    monkeypatch.setattr(vps_update, "ROOT", tmp_path)
    archive = tmp_path / "out.tar.gz"

    count = vps_update.build_archive(archive)

    with tarfile.open(archive) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert count == len(members)
        assert ".env" not in members
        assert not any(n.startswith("tests/") or "__pycache__" in n for n in members)
        assert "config/sources.json" in members and "pyproject.toml" in members
        script = members["scripts/vps_update_remote.sh"]
        assert script.mode == 0o755 and script.uid == 0
        assert members["src/jobradar/quality.py"].mode == 0o644
        assert tar.extractfile(script).read() == b"line one\nline two\n"


@pytest.mark.parametrize(
    "name",
    [
        "config/.env.prod",
        "config/reader.session",
        "scripts/backup.dump",
        "docs/jobradar_ed25519",
        "src/server.key",
    ],
)
def test_secret_like_file_aborts_packing(tmp_path, monkeypatch, name):
    fake_project(tmp_path)
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text("secret")
    monkeypatch.setattr(vps_update, "ROOT", tmp_path)

    with pytest.raises(SystemExit, match="secret-like"):
        vps_update.build_archive(tmp_path / "out.tar.gz")


def test_missing_update_files_abort_before_upload(tmp_path, monkeypatch):
    monkeypatch.setattr(vps_update, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="check out the updated branch"):
        vps_update.build_archive(tmp_path / "out.tar.gz")


def test_real_checkout_packs_without_secrets(tmp_path):
    archive = tmp_path / "real.tar.gz"
    vps_update.build_archive(archive)
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "migrations/versions/c4e2a9f1b7d3_source_quality.py" in names
    for asset in ("index.html", "app.js", "app.css", "icon.svg"):
        assert f"src/jobradar/static/{asset}" in names
    assert not any(vps_update.secret_like(Path(n)) for n in names)
    assert not any(n.startswith(("tests/", ".git/")) for n in names)
