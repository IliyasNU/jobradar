import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bootstrap_env = load_script("bootstrap_env")
deployment = load_script("deploy")


@pytest.fixture
def project(tmp_path):
    (tmp_path / ".env.example").write_text(
        (ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "compose.yaml").write_text("name: jobradar\n", encoding="utf-8")
    bootstrap_env.bootstrap(tmp_path)
    return tmp_path


def test_bootstrap_unique_secrets_defaults_and_no_overwrite(project):
    values = deployment.environment(project, {})
    assert values["BOT_TOKEN"] == "" and values["ADMIN_TELEGRAM_ID"] == "0"
    assert values["TIMEZONE"] == "Asia/Almaty"
    assert len(values["POSTGRES_PASSWORD"]) == len(values["ADMIN_API_KEY"]) == 64
    assert values["POSTGRES_PASSWORD"] != values["ADMIN_API_KEY"]
    deployment.validate(values, False)
    original = (project / ".env").read_bytes()
    assert bootstrap_env.bootstrap(project) is False
    assert (project / ".env").read_bytes() == original


def commands(runner):
    return [call.args[0][10:] for call in runner.call_args_list]


def test_api_only_deployment_order(project):
    runner = Mock()
    deployment.deploy(project, runner=runner, overrides={})
    assert commands(runner) == [
        ["config", "--quiet"],
        ["build"],
        ["up", "-d", "--wait", "--wait-timeout", "180", "db"],
        ["run", "--rm", "migrate"],
        ["up", "-d", "--wait", "--wait-timeout", "180", "api"],
    ]
    for call in runner.call_args_list:
        assert call.args[0][:4] == ["docker", "compose", "--project-name", "jobradar"]
        assert call.kwargs["check"] is True
    assert runner.call_args_list[0].kwargs["capture_output"] is True


def test_worker_validation_happens_before_commands(project):
    runner = Mock()
    with pytest.raises(deployment.DeploymentError, match="BOT_TOKEN"):
        deployment.deploy(project, with_worker=True, runner=runner, overrides={})
    runner.assert_not_called()


def test_update_build_before_stop_and_worker_start(project):
    runner = Mock()
    current = (project / ".env").read_text(encoding="utf-8")
    (project / ".env").write_text(
        current.replace(
            "BOT_TOKEN=",
            "BOT_TOKEN=123456:" + "a" * 30,
        ).replace("ADMIN_TELEGRAM_ID=0", "ADMIN_TELEGRAM_ID=123456"),
        encoding="utf-8",
    )
    deployment.deploy(
        project,
        with_worker=True,
        update=True,
        runner=runner,
        overrides={},
    )
    assert commands(runner)[1:3] == [["build"], ["stop", "api", "worker"]]
    assert commands(runner)[-1][-2:] == ["api", "worker"]


@pytest.mark.parametrize("failed_step", [0, 1, 2, 3, 4])
def test_failure_stops_all_followup_commands(project, failed_step, capsys):
    runner = Mock(
        side_effect=[None] * failed_step
        + [
            subprocess.CalledProcessError(
                1,
                ["docker"],
                output="sensitive resolved secret",
                stderr="sensitive error",
            )
        ]
    )
    with pytest.raises(deployment.DeploymentError, match="deployment stopped"):
        deployment.deploy(project, runner=runner, overrides={})
    assert runner.call_count == failed_step + 1
    assert "sensitive" not in capsys.readouterr().out


def test_failed_build_does_not_stop_running_stack(project):
    runner = Mock(side_effect=[None, subprocess.CalledProcessError(1, ["docker"])])
    with pytest.raises(deployment.DeploymentError):
        deployment.deploy(project, update=True, runner=runner, overrides={})
    assert all("stop" not in command for command in commands(runner))


def test_skip_build_is_explicit(project):
    runner = Mock()
    deployment.deploy(project, skip_build=True, runner=runner, overrides={})
    assert ["build"] not in commands(runner)


def test_placeholders_rejected(project):
    values = deployment.environment(project, {})
    values["ADMIN_API_KEY"] = "replace_with_at_least_32_random_characters"
    with pytest.raises(deployment.DeploymentError, match="ADMIN_API_KEY"):
        deployment.validate(values, False)


def test_password_mismatch_rejected(project):
    values = deployment.environment(project, {})
    values["POSTGRES_PASSWORD"] = "another-password-000000000"
    with pytest.raises(deployment.DeploymentError, match="DATABASE_URL"):
        deployment.validate(values, False)


def test_host_token_does_not_override_compose_env_file(project):
    values = deployment.environment(
        project,
        {
            "BOT_TOKEN": "123456:" + "a" * 30,
            "ADMIN_TELEGRAM_ID": "123456",
        },
    )
    with pytest.raises(deployment.DeploymentError, match="BOT_TOKEN"):
        deployment.validate(values, True)


def test_host_database_password_conflict_is_detected(project):
    values = deployment.environment(project, {"POSTGRES_PASSWORD": "different-password-0000"})
    with pytest.raises(deployment.DeploymentError, match="DATABASE_URL"):
        deployment.validate(values, False)
