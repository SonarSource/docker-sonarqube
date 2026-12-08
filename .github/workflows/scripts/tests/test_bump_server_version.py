"""Edits the Server version in each file by pattern, and refuses versions from another line."""
import importlib.util
import runpy
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "bump", Path(__file__).parents[1] / "bump-server-version.py"
)
bump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump)

DOCKERFILE = "FROM eclipse-temurin:21-jre-noble\nARG SONARQUBE_VERSION={full}\nENV SONARQUBE_HOME=/opt/sonarqube\n"
DEFAULT_IMAGES = """{{
  "agent-orchestrator": {{
    "registry": "sonarsource",
    "name": "sonarqube-agent-orchestrator",
    "tag": "{example}"
  }},
  "sonarqube": {{
    "registry": "",
    "name": "sonarqube",
    "tag": "{example}"
  }}
}}
"""


def write_repo(root, full="2026.5.7.136475", example=None, with_agentic=True):
    """A branch like release/2026.5; `example` is the version the example files are on."""
    example = example or full
    short = ".".join(example.split(".")[:3])
    files = {
        ".github/github_env.yaml": f'versions:\n  current: "{".".join(full.split(".")[:3])}"\n  community_build: "26.9.0.129388"\n',
        **{path: DOCKERFILE.format(full=full) for path in bump.DOCKERFILES},
        "example-compose-files/sq-dce-custom-zip-postgres/Dockerfile-app":
            f"FROM sonarqube:{short}-datacenter-app\nCOPY --from=sonarqube:{short}-datacenter-app sonar.sh /\n",
        "example-compose-files/sq-dce-custom-zip-postgres/Dockerfile-search":
            f"FROM sonarqube:{short}-datacenter-search\nCOPY --from=sonarqube:{short}-datacenter-search sonar.sh /\n",
        "example-compose-files/sq-dce-custom-zip-postgres/README.md":
            f"11:33 sonarqube-datacenter-{example}.zip\nan export like this `export SONARQUBE_VERSION={example}` or\n",
        "example-compose-files/sq-dce-with-mcp-postgres/docker-compose.yml":
            f"    image: sonarqube:${{SONARQUBE_VERSION:-{short}-datacenter-app}}\n"
            f"    image: sonarqube:${{SONARQUBE_VERSION:-{short}-datacenter-search}}\n",
        "example-compose-files/sq-with-mcp-postgres/docker-compose.yml":
            f"    image: sonarqube:${{SONARQUBE_VERSION:-{short}-enterprise}}\n",
    }
    if with_agentic:
        files["agentic-compose-generator/default-images.json"] = DEFAULT_IMAGES.format(example=short)
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return root


@pytest.fixture
def output(tmp_path, monkeypatch):
    path = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


@pytest.fixture
def repo(tmp_path):
    return write_repo(tmp_path / "repo")


def read(root, path):
    return (root / path).read_text()


def test_patch_bumps_every_file(repo, output, capsys):
    assert bump.main(["bump", "2026.5.8.137000"], repo) == 0

    assert 'current: "2026.5.8"' in read(repo, ".github/github_env.yaml")
    for path in bump.DOCKERFILES:
        assert "ARG SONARQUBE_VERSION=2026.5.8.137000\n" in read(repo, path)
    zip_example = "example-compose-files/sq-dce-custom-zip-postgres"
    assert read(repo, f"{zip_example}/Dockerfile-app").count("sonarqube:2026.5.8-datacenter-app") == 2
    assert read(repo, f"{zip_example}/Dockerfile-search").count("sonarqube:2026.5.8-datacenter-search") == 2
    assert read(repo, f"{zip_example}/README.md") == (
        "11:33 sonarqube-datacenter-2026.5.8.137000.zip\n"
        "an export like this `export SONARQUBE_VERSION=2026.5.8.137000` or\n")
    assert read(repo, "example-compose-files/sq-dce-with-mcp-postgres/docker-compose.yml").count("2026.5.8-datacenter-") == 2
    assert "2026.5.8-enterprise" in read(repo, "example-compose-files/sq-with-mcp-postgres/docker-compose.yml")
    assert output.read_text() == "previous_version=2026.5.7.136475\nchanged=true\n"
    assert "Bumped from 2026.5.7.136475 to 2026.5.8.137000:" in capsys.readouterr().out


def test_only_the_sonarqube_image_moves_in_default_images(repo, output):
    bump.main(["bump", "2026.5.8.137000"], repo)

    images = read(repo, "agentic-compose-generator/default-images.json")
    assert '"name": "sonarqube-agent-orchestrator",\n    "tag": "2026.5.7"' in images
    assert '"name": "sonarqube",\n    "tag": "2026.5.8"' in images


def test_new_minor_on_master_bumps_files_on_different_previous_versions(tmp_path, output):
    master = write_repo(tmp_path / "master", full="2026.5.0.132233", example="2026.5.7.136475")

    assert bump.main(["bump", "2026.6.0.137003"], master) == 0

    assert 'current: "2026.6.0"' in read(master, ".github/github_env.yaml")
    assert "ARG SONARQUBE_VERSION=2026.6.0.137003" in read(master, bump.ENTERPRISE_DOCKERFILE)
    assert "sonarqube-datacenter-2026.6.0.137003.zip" in read(master, "example-compose-files/sq-dce-custom-zip-postgres/README.md")
    assert "2026.6.0-enterprise" in read(master, "example-compose-files/sq-with-mcp-postgres/docker-compose.yml")
    assert output.read_text() == "previous_version=2026.5.0.132233\nchanged=true\n"


def test_older_lines_without_the_agentic_files(tmp_path, output):
    branch = write_repo(tmp_path / "release-2025.4", full="2025.4.12.135617", with_agentic=False)
    (branch / "example-compose-files/sq-with-mcp-postgres/docker-compose.yml").unlink()

    assert bump.main(["bump", "2025.4.13.137002"], branch) == 0

    assert "ARG SONARQUBE_VERSION=2025.4.13.137002" in read(branch, bump.ENTERPRISE_DOCKERFILE)
    assert not (branch / "agentic-compose-generator/default-images.json").exists()


def test_same_version_changes_nothing(repo, output, capsys):
    before = read(repo, bump.ENTERPRISE_DOCKERFILE)

    assert bump.main(["bump", "2026.5.7.136475"], repo) == 0

    assert read(repo, bump.ENTERPRISE_DOCKERFILE) == before
    assert output.read_text() == "previous_version=2026.5.7.136475\nchanged=false\n"
    assert "Already on 2026.5.7.136475" in capsys.readouterr().out


@pytest.mark.parametrize("version, message", [
    ("2026.5.6.135699", "2026.5.6.135699 is older than the current 2026.5.7.136475"),
    ("2026.6.1.137000", "patch 2026.6.1.137000 does not belong to the 2026.5 line of this branch"),
    ("2026.5.0.137000", "2026.5.0.137000 is older than the current 2026.5.7.136475"),
    ("2026.5.8", "'2026.5.8' is not a SonarQube Server version like 2026.5.8.137012"),
    ("26.12.0.136340", "'26.12.0.136340' is not a SonarQube Server version like 2026.5.8.137012"),
])
def test_refuses_versions_that_do_not_fit_the_branch(repo, output, capsys, version, message):
    before = read(repo, bump.ENTERPRISE_DOCKERFILE)

    assert bump.main(["bump", version], repo) == 1

    assert f"::error::{message}" in capsys.readouterr().out
    assert read(repo, bump.ENTERPRISE_DOCKERFILE) == before


def test_new_minor_must_be_newer_than_the_line_of_the_branch():
    with pytest.raises(ValueError, match="2026.5.0.2 is not a newer minor than 2026.5.0.1"):
        bump.check_release_line((2026, 5, 0, 2), (2026, 5, 0, 1))


def test_fails_when_a_required_file_is_missing(repo, output, capsys):
    (repo / "commercial-editions/developer/Dockerfile").unlink()

    assert bump.main(["bump", "2026.5.8.137000"], repo) == 1

    assert "::error::commercial-editions/developer/Dockerfile is missing" in capsys.readouterr().out


def test_fails_when_a_file_no_longer_has_the_expected_format(repo, output, capsys):
    (repo / "example-compose-files/sq-with-mcp-postgres/docker-compose.yml").write_text("image: sonarqube:latest\n")

    assert bump.main(["bump", "2026.5.8.137000"], repo) == 1

    assert ("::error::example-compose-files/sq-with-mcp-postgres/docker-compose.yml no longer matches"
            in capsys.readouterr().out)


def test_fails_when_the_enterprise_dockerfile_has_no_version(repo, output, capsys):
    (repo / bump.ENTERPRISE_DOCKERFILE).write_text("FROM eclipse-temurin:21-jre-noble\n")

    assert bump.main(["bump", "2026.5.8.137000"], repo) == 1

    assert f"::error::{bump.ENTERPRISE_DOCKERFILE} has no ARG SONARQUBE_VERSION line" in capsys.readouterr().out


def test_usage_without_a_version(repo, capsys):
    assert bump.main(["bump"], repo) == 1

    assert "Usage: bump-server-version.py <server_version>" in capsys.readouterr().out


def test_running_as_a_script_exits_with_the_result(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bump-server-version.py"])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(Path(__file__).parents[1] / "bump-server-version.py"), run_name="__main__")

    assert exit_info.value.code == 1
