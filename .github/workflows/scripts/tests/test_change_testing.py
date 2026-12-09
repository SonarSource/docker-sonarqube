"""The trusted boundary of the change-testing workflow: what is collected, what the agent may ask for, and
what is published."""
import importlib.util
import io
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

HARNESS = Path(__file__).parents[3] / "change-testing"
spec = importlib.util.spec_from_file_location("change_testing", Path(__file__).parents[1] / "change-testing.py")
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)

CATALOG = ct.load_catalog(HARNESS / "environments.json")


def commit(repo, path, text, message):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", "-b", "master"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    commit(tmp_path, "README.md", "start\n", "start")
    subprocess.run(["git", "tag", "26.11.0.1"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    for name in ("TRUSTED", "STATE", "ACTIONS_LOG", "SECRETS"):
        monkeypatch.setattr(ct, name, {"TRUSTED": tmp_path / "state", "STATE": tmp_path / "state/state.json",
                                       "ACTIONS_LOG": tmp_path / "state/actions.jsonl",
                                       "SECRETS": tmp_path / "secrets.json"}[name])
    monkeypatch.setattr(ct, "HARNESS", HARNESS)
    monkeypatch.setattr(ct, "CATALOG", HARNESS / "environments.json")
    return tmp_path


def no_fetch(_url):
    raise urllib.error.URLError("offline")


# ---- collect ------------------------------------------------------------------------------------

def test_collect_keeps_changes_outside_ci_with_their_areas(repo):
    image = commit(repo, "community-build/Dockerfile", "FROM x\n", "SONAR-1 Bump the image")
    commit(repo, ".github/workflows/ci.yml", "on: push\n", "ci only")
    commit(repo, ".trivyignore.yaml", "x\n", "trivy only")
    example = commit(repo, "example-compose-files/a/docker-compose.yml", "a\n", "mixed")
    commit(repo, ".github/workflows/ci.yml", "on: pull_request\n", "still ci")
    context = ct.collect(CATALOG, "26.11.0.1", "HEAD", fetch=no_fetch)
    assert [c["sha"] for c in context["commits"]] == [image, example]
    assert [c["areas"] for c in context["commits"]] == [["community-image"], ["compose-examples"]]
    assert len(context["excluded_commits"]) == 3
    assert all(".github" not in line for c in context["commits"] for line in c["files"])


def test_security_fixes_are_excluded_by_their_message_with_a_neutral_reason(repo):
    commit(repo, "agentic-compose-generator/generate.py", "x\n", "SONAR-2 Fix SSF-123")
    listed = commit(repo, "agentic-compose-generator/generate.py", "y\n", "excluded")
    catalog = {**CATALOG, "excluded_commits": {listed: "out of scope for this workflow"}}
    context = ct.collect(catalog, "26.11.0.1", "HEAD", fetch=no_fetch)
    assert context["commits"] == []
    assert {e["reason"] for e in context["excluded_commits"]} == {ct.NEUTRAL_REASON}
    assert "secur" not in json.dumps(context["excluded_commits"]).lower()


def test_only_public_tickets_are_read_without_credentials(repo):
    commit(repo, "community-build/Dockerfile", "FROM x\n", "SONAR-7 Bump, see SPE-9")
    asked = []

    def fetch(url):
        asked.append(url)
        return json.dumps({"fields": {"summary": "Bump it", "issuetype": {"name": "Task"}, "description": {
            "type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Why."}]}]}}})
    context = ct.collect(CATALOG, "26.11.0.1", "HEAD", fetch=fetch)
    assert len(asked) == 1 and "/issue/SONAR-7?" in asked[0]
    assert context["commits"][0]["tickets"] == [{"key": "SONAR-7", "type": "Task", "summary": "Bump it",
                                                 "description": "Why."}]


def test_an_unreadable_ticket_is_left_out(repo):
    commit(repo, "community-build/Dockerfile", "FROM x\n", "SONAR-8 Restricted")
    assert ct.collect(CATALOG, "26.11.0.1", "HEAD", fetch=no_fetch)["commits"][0]["tickets"] == []


def test_collect_stays_under_the_prompt_limit(repo):
    commit(repo, "community-build/big.txt", "x" * 50000 + "\n", "big")
    catalog = {**CATALOG, "limits": {**CATALOG["limits"], "max_context_bytes": 10000}}
    context = ct.collect(catalog, "26.11.0.1", "HEAD", fetch=no_fetch)
    assert len(json.dumps(context).encode()) <= 10000
    assert context["commits"][0]["diff_truncated"]


def test_the_base_is_the_last_release_tag_of_the_branch(repo):
    commit(repo, "a.txt", "a\n", "a")
    subprocess.run(["git", "tag", "2026.5.5"], cwd=repo, check=True)  # a Server tag, not a master release
    commit(repo, "b.txt", "b\n", "b")
    assert ct.resolve_base(CATALOG, "HEAD", "master")[0] == "26.11.0.1"
    assert ct.resolve_base(CATALOG, "HEAD", "release/2026.5")[0] == "2026.5.5"


def test_regression_mode_tests_the_areas_tested_least_recently():
    history = {"runs": [{"date": "2026-12-01", "areas": ["community-image"]},
                        {"date": "2026-12-05", "areas": ["compose-examples"]}]}
    assert ct.pick_regression_areas(CATALOG, history, 2) == ["agentic-compose-generator", "community-image"]


# ---- snapshot and prompt ------------------------------------------------------------------------

def test_procedures_are_the_bash_blocks_with_their_placeholders():
    markdown = "# Moving\n\nText\n\n```bash\ndocker run -v <project>_data:/v alpine ls\n```\n\n```yaml\nx: 1\n```\n"
    blocks = ct.code_blocks(markdown)
    assert blocks == [{"heading": "Moving", "code": "docker run -v <project>_data:/v alpine ls"}]


def test_procedures_accept_plain_values_for_their_placeholders_only():
    procedure = {"id": "README.md#1", "code": "docker volume inspect <project>_data <other>",
                 "placeholders": ["<other>", "<project>"]}
    assert ct.procedure_command(procedure, {"<project>": "ct-x", "<other>": "v1"}) == \
        "docker volume inspect ct-x_data v1"
    for substitutions, message in (({"<project>": "ct-x"}, "fill in <other>"),
                                   ({"<project>": "x; rm -rf /", "<other>": "v"}, "must match"),
                                   ({"<project>": "$(id)", "<other>": "v"}, "must match"),
                                   ({"<nope>": "x"}, "not a placeholder")):
        with pytest.raises(ct.PlanError, match=message):
            ct.procedure_command(procedure, substitutions)


def test_snapshot_keeps_head_and_base_compose_files_and_procedures(repo):
    compose = "example-compose-files/sq-with-postgres/docker-compose.yml"
    commit(repo, compose, "services: {sonarqube: {image: old}}\n", "old example")
    subprocess.run(["git", "tag", "26.12.0.1"], cwd=repo, check=True)
    commit(repo, compose, "services: {sonarqube: {image: new}}\n", "new example")
    commit(repo, "example-compose-files/README.md", "# Move\n\n```bash\necho <project>\n```\n", "docs")
    ct.cmd_snapshot(type("Args", (), {"base": "26.12.0.1"})())
    (repo / compose).write_text("services: {sonarqube: {image: evil, privileged: true}}\n")
    snapshots = repo / "state/compose/compose-sq-with-postgres"
    assert "new" in (snapshots / "head.yml").read_text() and "old" in (snapshots / "base.yml").read_text()
    assert ct.read_json("procedures.json")[0]["placeholders"] == ["<project>"]


def test_prompt_puts_the_rules_first_and_keeps_passwords_out(repo):
    ct.make_password_pool(2)
    prompt = ct.build_prompt("Test it.", {"credentials_file": str(ct.CREDENTIALS), "x": 1}, 100000)
    assert prompt.index("# Rules for every change-testing session") < prompt.index("# Test the docker-sonarqube")
    assert "untrusted" in prompt and "credentials.json" in prompt
    for password in ct.load_passwords().values():
        assert password not in prompt
    large = ct.build_prompt("Test it.", {"x": "y" * 2000}, 1000)
    assert "too large" in large and "yyyy" not in large


# ---- the action server's checks -----------------------------------------------------------------

@pytest.fixture
def executor(repo):
    (repo / "state").mkdir(exist_ok=True)
    ct.write_json(repo / "state/procedures.json", [
        {"id": "example-compose-files/README.md#1", "heading": "Move", "code": "docker compose ps <x>",
         "placeholders": ["<x>"]}])
    return ct.Executor(CATALOG)


def started(executor, environment="compose-sq-with-postgres", version="base", stopped=False):
    instance_id = f"{environment}-{len(executor.state['instances']) + 1}"
    executor.state["instances"][instance_id] = {"id": instance_id, "environment": environment, "version": version,
                                                "params": {}, "port": 10000, "stopped": stopped}
    return instance_id


def rejected(executor, action, message):
    entry = executor.submit(action)
    return entry["status"] == "rejected" and message in entry["output"]


def test_start_takes_known_environments_versions_and_parameter_values(executor):
    assert executor.submit({"id": "s1", "type": "start", "environment": "compose-sq-with-postgres",
                            "version": "base", "params": {"POSTGRES_VERSION": "16"}})["status"] == "queued"
    for action, message in (
            ({"id": "a", "type": "start", "environment": "generator"}, "start needs one of"),
            ({"id": "b", "type": "start", "environment": "host"}, "start needs one of"),
            ({"id": "c", "type": "start", "environment": "community-build", "version": "nightly"}, "can start at"),
            ({"id": "d", "type": "start", "environment": "compose-sq-with-postgres", "params": {"POSTGRES_VERSION": "9"}},
             "must be one of"),
            ({"id": "e", "type": "start", "environment": "community-build", "params": {"SONAR_X": "1"}},
             "is not one of")):
        assert rejected(executor, action, message), action


def test_start_respects_the_instance_limits(executor):
    started(executor)
    assert rejected(executor, {"id": "a", "type": "start", "environment": "compose-sq-with-postgres"}, "fixed container names")
    started(executor, "community-build")
    assert rejected(executor, {"id": "b", "type": "start", "environment": "community-build"}, "at most 2 instances")


def test_instance_actions_need_a_running_instance_and_upgrade_starts_at_base(executor):
    base = started(executor)
    head = started(executor, version="head")
    gone = started(executor, "community-build", stopped=True)
    assert executor.submit({"id": "u1", "type": "upgrade", "instance": base})["status"] == "queued"
    assert rejected(executor, {"id": "u2", "type": "upgrade", "instance": head}, "started at version base")
    assert rejected(executor, {"id": "r1", "type": "recreate", "instance": gone}, "is not running")
    assert rejected(executor, {"id": "r2", "type": "logs", "instance": None}, "is not running")


def test_procedures_run_against_compose_instances_only(executor):
    compose = started(executor)
    container = started(executor, "community-build", version="head")
    procedure = "example-compose-files/README.md#1"
    assert executor.submit({"id": "p1", "type": "run-procedure", "instance": compose, "procedure": procedure,
                            "substitutions": {"<x>": "db"}})["status"] == "queued"
    assert rejected(executor, {"id": "p2", "type": "run-procedure", "instance": container, "procedure": procedure,
                               "substitutions": {"<x>": "db"}}, "needs a Compose instance")
    assert rejected(executor, {"id": "p3", "type": "run-procedure", "instance": compose, "procedure": "x#9"},
                    "unknown procedure")


def test_ids_are_unique_and_unknown_actions_refused(executor):
    assert executor.submit({"id": "g1", "type": "generate", "args": ["--edition", "enterprise"]})["status"] == "queued"
    assert rejected(executor, {"id": "g1", "type": "generate", "args": []}, "already used")
    assert rejected(executor, {"id": "../x", "type": "logs"}, "needs an id")
    assert rejected(executor, {"id": "x", "type": "shell"}, "unknown action")
    for args in (["--out", "/tmp/x"], ["--out=x"], ["--profile=p.json"], "--edition enterprise", [1]):
        assert rejected(executor, {"id": f"g-{len(executor.seen)}", "type": "generate", "args": args}, "")
    assert rejected(executor, {"id": "c1", "type": "compose-config", "path": "example-compose-files"}, "outside")


def test_rejections_are_logged_for_the_report(executor):
    executor.submit({"id": "x", "type": "shell"})
    assert [e["status"] for e in ct.Executor.log_entries()] == ["rejected"]


def test_the_action_server_queues_runs_and_reports_actions(executor, monkeypatch):
    monkeypatch.setattr(executor, "dispatch", lambda action: ("ok", f"did {action['id']}", {}))
    server = ct.make_server(executor, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"

    def post(body):
        request = urllib.request.Request(f"{url}/actions", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())
    try:
        assert post({"id": "x", "type": "shell"})[0] == 400
        code, entry = post({"id": "g1", "type": "generate", "args": ["--edition", "enterprise"]})
        assert code == 202 and entry["status"] == "queued"
        for _ in range(50):
            result = json.loads(urllib.request.urlopen(f"{url}/actions/g1").read())
            if result["status"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        assert result["status"] == "ok" and result["output"] == "did g1"
        assert json.loads(urllib.request.urlopen(f"{url}/instances").read()) == []
    finally:
        server.shutdown()


def test_compose_instances_change_only_the_image_and_a_loopback_port(executor, repo):
    instance = ct.Instance(CATALOG, executor.state["instances"][started(executor)])
    files = instance.compose_files("head")
    override = Path(files[1]).read_text()
    assert "local/sonarqube:community-build" in override and '"127.0.0.1:10000:9000"' in override
    assert files[0].endswith("compose-sq-with-postgres/head.yml")
    environment = instance.compose_environment()
    assert environment["COMPOSE_PROJECT_NAME"] == f"ct-{instance.id}"
    assert "PORTKEY_API_KEY" not in environment and "GH_TOKEN" not in environment


def test_commands_built_from_model_input_run_as_the_agent_user(monkeypatch):
    monkeypatch.setattr(ct, "AGENT_USER", "codex-agent")
    command, env = ct.as_agent(["python3", "generate.py"])
    assert command[:5] == ["sudo", "-n", "-u", "codex-agent", "-H"]
    assert "env" in command and "-i" in command and command[-2:] == ["python3", "generate.py"]
    assert env is None


# ---- report -------------------------------------------------------------------------------------

def context_of(*shas, mode="changes", areas=()):
    return {"base": "26.11.0.1", "head": "h", "mode": mode, "regression_areas": list(areas),
            "commits": [{"sha": sha, "subject": f"subject {sha[:3]}", "areas": ["compose-examples"]} for sha in shas],
            "excluded_commits": []}


def scenario(kind="persistence", result="pass", could_fail="the project is missing", actions=("a1",)):
    return {"kind": kind, "description": f"{kind} check", "could_fail_because": could_fail,
            "actions": list(actions), "result": result}


def actions_log(*ids, start="2026-12-08T10:00:00Z", end="2026-12-08T10:30:00Z"):
    return [{"id": i, "status": "ok", "finished_at": start if n == 0 else end} for n, i in enumerate(ids)]


def test_a_pass_that_could_not_fail_or_cites_no_real_action_is_inconclusive():
    sha = "a" * 40
    report = {"changes": [{"commit": sha[:7], "area": "compose-examples", "verdict": "ok", "scenarios": [
        scenario(could_fail=""), scenario(actions=("ghost",)), scenario()]}], "bugs": []}
    reviewed = ct.review_report(report, context_of(sha), CATALOG, actions_log("a1", "a2"))
    results = [s["result"] for s in reviewed["changes"][0]["scenarios"]]
    assert results == ["inconclusive", "inconclusive", "pass"]
    assert reviewed["changes"][0]["commit"] == sha


def test_depth_and_duration_are_measured_not_taken_from_the_model():
    sha = "a" * 40
    shallow = {"changes": [{"commit": sha, "area": "compose-examples", "verdict": "ok",
                            "scenarios": [scenario("fresh-install"), scenario("persistence")]}], "bugs": []}
    reviewed = ct.review_report(shallow, context_of(sha), CATALOG,
                                actions_log("a1", "a2", end="2026-12-08T10:05:00Z"))
    assert reviewed["changes"][0]["depth"]["below_minimum"] is True
    assert reviewed["review"]["active_minutes"] == 5.0
    assert any("under the 20 min minimum" in note for note in reviewed["review"]["notes"])
    deep = {"changes": [{"commit": sha, "area": "compose-examples", "verdict": "ok", "scenarios": [
        scenario(k) for k in ("fresh-install", "persistence", "upgrade", "parameters", "docs-procedure")]}], "bugs": []}
    assert ct.review_report(deep, context_of(sha), CATALOG, actions_log("a1", "a2"))["changes"][0]["depth"][
        "below_minimum"] is False


def test_missing_and_unknown_commits_are_reported():
    sha, other = "a" * 40, "b" * 40
    report = {"changes": [{"commit": "c" * 7, "area": "x", "verdict": "ok", "scenarios": []}], "bugs": []}
    notes = ct.review_report(report, context_of(sha, other), CATALOG, [])["review"]["notes"]
    assert any("unknown commit" in n for n in notes)
    assert any(f"no result for commit {sha[:7]}" in n for n in notes)


def test_the_summary_never_describes_set_aside_items_and_escapes_the_rest():
    shas = ["a" * 40, "b" * 40]
    report = {"summary": "One <b>bug</b>.", "set_aside_for_private_review": 1, "changes": [
        {"commit": shas[0], "area": "compose-examples", "verdict": "bugs-found", "scenarios": [scenario()]},
        {"commit": shas[1], "area": "compose-examples", "verdict": "set-aside", "coverage": "hidden-coverage",
         "scenarios": [scenario(kind="edge-case")]}],
        "bugs": [{"id": "pg-data-lost", "rank": 1, "title": "Data | lost", "commit": shas[0], "severity": "data-loss",
                  "regression": "likely", "steps_to_reproduce": ["curl <x>"], "expected": "kept", "actual": "lost",
                  "evidence": ["<script>"], "root_cause": ""}], "leads_for_next_time": [], "limitations": []}
    reviewed = ct.review_report(report, context_of(*shas), CATALOG, actions_log("a1", "a2"))
    summary = ct.render_summary(reviewed, context_of(*shas))
    for hidden in ("bbbbbbb", "hidden-coverage", "subject bbb"):
        assert hidden not in summary
    assert "1 item(s) were set aside" in summary
    assert "Data &#124; lost" in summary and "&lt;script&gt;" in summary and "&lt;b&gt;" in summary


def test_report_schema_is_strict_and_matches_the_catalog():
    schema = json.loads((HARNESS / "report.schema.json").read_text())
    scenario_schema = schema["properties"]["changes"]["items"]["properties"]["scenarios"]["items"]
    assert scenario_schema["properties"]["kind"]["enum"] == list(CATALOG["scenario_kinds"])

    def strict(node):  # what OpenAI structured outputs require
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert sorted(node["required"]) == sorted(node["properties"])
            for child in node["properties"].values():
                strict(child)
        if "items" in node:
            strict(node["items"])
    strict(schema)
    severities = schema["properties"]["bugs"]["items"]["properties"]["severity"]["enum"]
    assert "security" not in " ".join(severities)


def test_no_excluded_commit_is_described_as_security_relevant():
    for reason in CATALOG["excluded_commits"].values():
        assert "secur" not in reason.lower()


# ---- upload -------------------------------------------------------------------------------------

def test_scrub_covers_every_file_and_verify_blocks_the_upload(repo):
    ct.make_password_pool(1)
    password = ct.take_password("community-build-1")
    session = repo / "session"
    session.mkdir()
    (session / "prompt.md").write_text(f"password {password} here")
    (session / "logs.txt").write_text("nothing")
    with pytest.raises(SystemExit, match="prompt.md"):
        ct.cmd_verify(type("Args", (), {"root": session})())
    ct.scrub(ct.load_passwords().values(), session)
    assert (session / "prompt.md").read_text() == "password *** here"
    ct.cmd_verify(type("Args", (), {"root": session})())


def test_a_procedure_can_run_only_the_alternative_that_applies():
    procedure = {"id": "README.md#1", "code": "# variant A\necho <a>\n# variant B\necho <b>",
                 "placeholders": ["<a>", "<b>"]}
    assert ct.procedure_command(procedure, {"<b>": "x"}, [3, 4]) == "# variant B\necho x"
    for lines in ([0, 2], [3, 9], [4, 3], "1-2", [1]):
        with pytest.raises(ct.PlanError, match="lines must be"):
            ct.procedure_command(procedure, {"<a>": "x", "<b>": "y"}, lines)


def test_the_embedded_database_image_is_never_upgraded(executor):
    h2 = started(executor, "community-build", version="base")
    assert rejected(executor, {"id": "u1", "type": "upgrade", "instance": h2}, "cannot be upgraded")


def test_volumes_is_a_read_only_action_on_a_running_instance(executor, monkeypatch):
    calls = []
    monkeypatch.setattr(ct, "docker", lambda *args, **kw: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""))
    instance = started(executor)
    assert executor.submit({"id": "v1", "type": "volumes", "instance": instance})["status"] == "queued"
    status, output, _ = executor.dispatch({"id": "v1", "type": "volumes", "instance": instance})
    assert status == "ok" and "dangling volumes" in output
    assert all(args[0] in ("volume", "inspect", "ps") for args in calls)
    assert not any(word in args for args in calls for word in ("rm", "prune", "create"))


def test_passwords_are_made_and_masked_before_the_session(repo, capsys):
    ct.make_password_pool(3)
    out = capsys.readouterr().out
    passwords = list(ct.load_passwords().values())
    assert len(passwords) == 3
    for password in passwords:
        assert f"::add-mask::{password}" in out
    first = ct.take_password("community-build-1")
    assert ct.take_password("community-build-1") == first


def test_procedure_values_are_plain_names_and_the_project_is_fixed():
    procedure = {"id": "README.md#1", "code": "docker run -v <project>_data:/v -v <anonymous-volume>:/from alpine ls",
                 "placeholders": ["<anonymous-volume>", "<project>"]}
    volume = "4f2c" * 16
    assert ct.procedure_command(procedure, {"<anonymous-volume>": volume}, None, {"<project>": "ct-x-1"}) == \
        f"docker run -v ct-x-1_data:/v -v {volume}:/from alpine ls"
    for value in ("/", "/home/runner", "../x", "a:b"):
        with pytest.raises(ct.PlanError, match="must match"):
            ct.procedure_command(procedure, {"<anonymous-volume>": value}, None, {"<project>": "ct-x-1"})
    with pytest.raises(ct.PlanError, match="is always ct-x-1"):
        ct.procedure_command(procedure, {"<project>": "other", "<anonymous-volume>": volume}, None, {"<project>": "ct-x-1"})


def test_queued_starts_count_against_the_limits(executor):
    assert executor.submit({"id": "s1", "type": "start", "environment": "compose-sq-with-postgres"})["status"] == "queued"
    assert rejected(executor, {"id": "s2", "type": "start", "environment": "compose-sq-with-postgres"},
                    "fixed container names")
    assert executor.submit({"id": "s3", "type": "start", "environment": "community-build"})["status"] == "queued"
    assert rejected(executor, {"id": "s4", "type": "start", "environment": "community-build"}, "at most 2 instances")


def test_dot_ids_are_refused(executor):
    assert rejected(executor, {"id": "..", "type": "generate", "args": []}, "needs an id")


def test_compose_reads_no_env_file_from_the_workspace(executor, repo):
    instance = ct.Instance(CATALOG, executor.state["instances"][started(executor)])
    directory = instance.project_directory()
    assert repo / "state" in directory.parents or directory == (repo / "state/compose/compose-sq-with-postgres").resolve()
    assert instance.compose_environment()["COMPOSE_PROJECT_DIRECTORY"] == str(directory)


def test_publish_scrubs_passwords_and_keeps_set_aside_items_out_of_the_upload(repo, monkeypatch):
    summary_file = repo / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    ct.make_password_pool(1)
    password = ct.take_password("community-build-1")
    shas = ["a" * 40, "b" * 40]
    ct.export("context.json", context_of(*shas))
    (repo / "state/report-raw.json").write_text(json.dumps({
        "summary": f"used {password}", "changes": [
            {"commit": shas[0], "area": "compose-examples", "verdict": "ok", "scenarios": [scenario()]},
            {"commit": shas[1], "area": "compose-examples", "verdict": "set-aside", "coverage": "hidden", "scenarios": []}],
        "bugs": []}))
    ct.cmd_publish(None)
    uploaded = (repo / "state/report.json").read_text()
    assert password not in summary_file.read_text()
    assert password not in uploaded
    assert "hidden" not in uploaded
    assert not (repo / "state/report-raw.json").exists()


def test_history_is_downloaded_without_sending_the_token_to_the_blob_store(monkeypatch):
    sent = []

    class Redirecting:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, 302, "Found", {"Location": "https://blob.example/x"}, None)
    monkeypatch.setattr(ct.urllib.request, "build_opener", lambda *_: Redirecting())

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b"zip"

    def urlopen(target, timeout):
        sent.append(target)
        return Response()
    monkeypatch.setattr(ct.urllib.request, "urlopen", urlopen)
    assert ct.download_artifact("o/r", "secret-token", 7) == b"zip"
    assert sent == ["https://blob.example/x"]


# ---- review of the session's trust boundary -----------------------------------------------------

def test_agent_files_are_never_read_through_a_link_or_outside_work(repo):
    (repo / "secret.json").write_text('{"token": "runner-only"}')
    out = repo / ct.WORK / "out"
    out.mkdir(parents=True)
    (out / "report.json").symlink_to(repo / "secret.json")
    with pytest.raises(ValueError, match="link or outside"):
        ct.read_agent_file(out / "report.json")
    with pytest.raises(ValueError, match="link or outside"):
        ct.read_agent_file(repo / "secret.json")
    (out / "real.json").write_text("{}")
    assert ct.read_agent_file(out / "real.json") == b"{}"


def test_a_planted_symlink_is_replaced_not_followed(repo):
    target = repo / "executor.py"
    target.write_text("trusted")
    (repo / ct.WORK).mkdir(parents=True)
    (repo / ct.CREDENTIALS).symlink_to(target)
    ct.make_password_pool(1)
    ct.take_password("community-build-1")
    ct.save_credentials()
    assert target.read_text() == "trusted"
    assert not (repo / ct.CREDENTIALS).is_symlink()


def test_keep_refuses_a_symlinked_report(repo):
    (repo / "secret.json").write_text('{"summary": "runner-only"}')
    out = repo / ct.WORK / "out"
    out.mkdir(parents=True)
    (out / "report.json").symlink_to(repo / "secret.json")
    (repo / "state").mkdir()
    ct.cmd_keep(type("Args", (), {"result": str(out / "report.json")})())
    assert not (repo / "state/report-raw.json").exists()


def test_the_report_keeps_the_schema_keys_and_types_only():
    raw = {"summary": "s", "extra": "leaked", "changes": [
        {"commit": "abc1234", "verdict": "ok", "note": "leaked", "scenarios": ["x", {"kind": "upgrade", "x": 1}]}],
        "bugs": [{"title": "t", "evidence": "one string", "steps_to_reproduce": [1, {"x": 2}], "rank": "1"}, "bad"],
        "set_aside_for_private_review": -3}
    cleaned = ct.clean_report(raw)
    assert "extra" not in cleaned
    assert "note" not in cleaned["changes"][0]
    assert cleaned["changes"][0]["scenarios"] == [{"kind": "upgrade", "description": "", "could_fail_because": "",
                                                   "actions": [], "result": ""}]
    assert cleaned["bugs"][0]["evidence"] == ["one string"]
    assert cleaned["bugs"][0]["steps_to_reproduce"] == ["1"]
    assert cleaned["bugs"][0]["rank"] == 99
    assert len(cleaned["bugs"]) == 1
    assert cleaned["set_aside_for_private_review"] == 0
    assert ct.clean_report("not a report")["changes"] == []


def test_history_is_read_only_from_this_repository_default_branch_runs(monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("history.json", json.dumps({"runs": [{"date": "master"}]}))
    runs = [{"id": 1, "head_branch": "master", "event": "pull_request", "repository": {"id": 9}, "head_repository": {"id": 9}},
            {"id": 2, "head_branch": "master", "event": "workflow_dispatch", "repository": {"id": 9},
             "head_repository": {"id": 666}},  # a fork's branch called master
            {"id": 3, "head_branch": "master", "event": "workflow_dispatch", "repository": {"id": 9},
             "head_repository": {"id": 9}}]
    asked = []

    def api(_repository, _token, path):
        asked.append(path)
        if "/workflows/" in path:
            return {"workflow_runs": runs}
        return {"artifacts": [{"id": 30, "expired": False}]}
    monkeypatch.setattr(ct, "github_api", api)
    history = ct.load_history("o/r", "t", fetch_zip=lambda a: archive.getvalue(), branch="master")
    assert history["runs"][0]["date"] == "master"
    assert asked[1] == "/actions/runs/3/artifacts?name=change-testing-history"
    assert ct.load_history("o/r", "t", branch="") == {"runs": []}


def test_the_temporary_file_is_never_a_planted_name(repo, monkeypatch):
    target = repo / "executor.py"
    target.write_text("trusted")
    (repo / ct.WORK).mkdir(parents=True)
    # Every name the old code could have used, planted as links to the trusted file.
    for pid in range(1, 64):
        (repo / ct.WORK / f".credentials.json.{pid}.tmp").symlink_to(target)
    monkeypatch.setattr(ct.os, "getpid", lambda: 7)
    ct.write_atomic(ct.CREDENTIALS, "{}")
    assert target.read_text() == "trusted"
    assert (repo / ct.CREDENTIALS).read_text() == "{}"
    assert oct((repo / ct.CREDENTIALS).stat().st_mode & 0o777) == "0o640"


def test_a_start_in_progress_counts_once(executor, monkeypatch):
    seen = {}

    def up(instance):
        seen["pending"] = dict(executor.pending)
        return subprocess.CompletedProcess([], 1, "", "no room")
    monkeypatch.setattr(ct.Instance, "up", up)
    action = {"id": "s1", "type": "start", "environment": "community-build"}
    assert executor.submit(action)["status"] == "queued"
    executor.run(action)
    assert seen["pending"] == {}
    assert executor.pending == {}


def test_a_seed_retry_never_changes_the_password_twice(repo, monkeypatch):
    ct.make_password_pool(1)
    calls, failures = [], ["/api/projects/create"]

    def api(port, path, auth=None, data=None):
        calls.append(path)
        if path in failures:
            failures.remove(path)
            raise urllib.error.URLError("timeout")
        return "{}"
    monkeypatch.setattr(ct, "api", api)
    instance = ct.Instance(CATALOG, {"id": "community-build-1", "environment": "community-build", "version": "head",
                                     "params": {}, "port": 10000})
    with pytest.raises(urllib.error.URLError):
        ct.secure_and_seed(instance, CATALOG)
    ct.secure_and_seed(instance, CATALOG)
    assert calls == ["/api/users/change_password", "/api/projects/create", "/api/projects/create"]
    assert instance.data["seed"] == {"project": "ct-seed"}


def test_read_only_actions_answer_at_once(executor, monkeypatch):
    monkeypatch.setattr(executor, "dispatch", lambda action: ("ok", f"ran {action['type']}", {}))
    server = ct.make_server(executor, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    instance = started(executor)
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/actions", method="POST",
                                         data=json.dumps({"id": "v1", "type": "volumes", "instance": instance}).encode())
        with urllib.request.urlopen(request) as response:
            assert response.status == 200
            assert json.loads(response.read())["output"] == "ran volumes"
    finally:
        server.shutdown()


def test_teardown_keeps_a_public_action_summary_without_purposes_or_outputs(repo, monkeypatch):
    monkeypatch.setattr(ct, "docker", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    (repo / "state").mkdir()
    ct.ACTIONS_LOG.write_text(json.dumps({"id": "a1", "type": "logs", "status": "ok", "purpose": "secret-purpose",
                                          "output": "secret-output"}) + "\n")
    ct.cmd_teardown(None)
    summary = (repo / "state/actions-summary.jsonl").read_text()
    assert "secret" not in summary
    assert '"id": "a1"' in summary


def test_a_failed_upgrade_brings_base_back(executor, monkeypatch):
    instance_id = started(executor)
    ups = []

    def up(instance):
        ups.append(instance.data["version"])
        return subprocess.CompletedProcess([], 1 if instance.data["version"] == "head" else 0, "", "")
    monkeypatch.setattr(ct.Instance, "up", up)
    monkeypatch.setattr(ct.Instance, "down", lambda self, keep_volumes=True: subprocess.CompletedProcess([], 0, "", ""))
    status, output, _ = executor.dispatch({"id": "u1", "type": "upgrade", "instance": instance_id,
                                          "params": {"POSTGRES_VERSION": "18"}})
    assert status == "failed"
    assert ups == ["head", "base"]
    assert executor.state["instances"][instance_id]["version"] == "base"
    assert executor.state["instances"][instance_id]["params"] == {}


def test_read_only_lookups_never_write_compose_files(executor, repo, monkeypatch):
    calls = []
    monkeypatch.setattr(ct, "docker", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, "abc\n", ""))
    instance = ct.Instance(CATALOG, executor.state["instances"][started(executor)])
    assert instance.container() == "abc"
    assert instance.containers() == ["abc"]
    assert not list((repo / "state").rglob("override*.yml"))
    assert all(call[0] == "ps" for call in calls)


def test_each_version_has_its_own_override(executor, repo):
    instance = ct.Instance(CATALOG, executor.state["instances"][started(executor)])
    head, base = instance.compose_files("head")[1], instance.compose_files("base")[1]
    assert head != base
    assert "community-build-base" in Path(base).read_text()
    assert "community-build-base" not in Path(head).read_text()


def test_a_half_written_log_line_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "ACTIONS_LOG", tmp_path / "actions.jsonl")
    ct.ACTIONS_LOG.write_text('{"id": "a", "status": "ok"}\n{"id": "b", "sta')
    assert ct.Executor.log_entries() == [{"id": "a", "status": "ok"}]
