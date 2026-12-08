"""The trusted boundary of the change-testing workflow: what is collected and what the model may ask for."""
import importlib.util
import json
import subprocess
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
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    commit(tmp_path, "README.md", "start\n", "start")
    subprocess.run(["git", "tag", "1.0"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def context_of(*shas):
    return {"commits": [{"sha": sha} for sha in shas]}


def test_collect_keeps_only_changes_outside_ci(repo):
    product = commit(repo, "community-build/Dockerfile", "FROM x\n", "bump image")
    commit(repo, ".github/workflows/ci.yml", "on: push\n", "ci only")
    commit(repo, ".trivyignore.yaml", "x\n", "trivy only")
    mixed = commit(repo, "example-compose-files/a.yml", "a\n", "mixed")
    commit(repo, ".github/workflows/ci.yml", "on: pull_request\n", "still ci")
    context = ct.collect(CATALOG, "1.0", "HEAD")
    assert [c["sha"] for c in context["commits"]] == [product, mixed]
    assert len(context["excluded_commits"]) == 3
    assert all(".github" not in line for c in context["commits"] for line in c["files"])


def test_collect_skips_denylisted_commits(repo):
    sha = commit(repo, "agentic-compose-generator/generate.py", "x\n", "excluded")
    catalog = {**CATALOG, "excluded_commits": {sha: "out of scope"}}
    context = ct.collect(catalog, "1.0", "HEAD")
    assert context["commits"] == []
    assert context["excluded_commits"][0]["reason"] == "out of scope"


def test_collect_stays_under_the_data_file_limit(repo):
    commit(repo, "big.txt", "x" * 50000 + "\n", "big")
    catalog = {**CATALOG, "limits": {**CATALOG["limits"], "max_context_bytes": 10000}}
    context = ct.collect(catalog, "1.0", "HEAD")
    assert len(json.dumps(context).encode()) <= 10000
    assert context["commits"][0]["diff_truncated"]


def test_plan_names_only_known_environments_and_commits():
    sha = "a" * 40
    plan = {"tests": [{"commit": sha[:7], "environments": ["generator"], "checks": ["run it"]}]}
    assert ct.validate_plan(plan, context_of(sha), CATALOG) == ["generator"]
    assert plan["tests"][0]["commit"] == sha
    with pytest.raises(ct.PlanError, match="unknown environment"):
        ct.validate_plan({"tests": [{"commit": sha, "environments": ["host"], "checks": []}]},
                         context_of(sha), CATALOG)
    with pytest.raises(ct.PlanError, match="not one of the commits"):
        ct.validate_plan({"tests": [{"commit": "b" * 40, "environments": ["generator"], "checks": []}]},
                         context_of(sha), CATALOG)


def rejected(result, state, message, seen=()):
    accepted, refused = ct.validate_round(result, context_of(), CATALOG, state, seen)
    return not accepted and len(refused) == 1 and message in refused[0]["output"]


def round_result(*actions, **changes):
    return {"status": "continue", "actions": list(actions), "findings": []} | changes


def test_round_actions_are_limited_to_the_catalog(repo):
    state = {"started": ["compose-sq-with-postgres", "community-build"]}
    ok = round_result({"id": "r1-recreate", "type": "recreate", "environment": "compose-sq-with-postgres"},
                      {"id": "r1-logs", "type": "logs", "environment": "community-build"})
    ct.validate_round(ok, context_of(), CATALOG, state)
    for action, message in (
            ({"id": "x", "type": "shell", "environment": "community-build"}, "unknown action"),
            ({"id": "x", "type": "logs", "environment": "host"}, "was not started"),
            ({"id": "x", "type": "recreate", "environment": "community-build"}, "needs a compose"),
            ({"id": "../x", "type": "logs", "environment": "community-build"}, "invalid or repeated")):
        assert rejected(round_result(action), state, message)
    assert rejected(round_result({"id": "r1-logs", "type": "logs", "environment": "community-build"}),
                    state, "invalid or repeated", {"r1-logs"})


def test_one_bad_action_does_not_cost_the_round(repo):
    state = {"started": ["community-build"]}
    accepted, refused = ct.validate_round(round_result(
        {"id": "ok", "type": "logs", "environment": "community-build"},
        {"id": "bad", "type": "generate", "args": ["--out", "/tmp"]}), context_of(), CATALOG, state)
    assert [a["id"] for a in accepted] == ["ok"]
    assert refused[0]["id"] == "bad" and refused[0]["status"] == "rejected" and "--out" in refused[0]["output"]


def test_generate_keeps_its_own_output_and_runs_no_profile(repo):
    state = {"started": []}
    for args in (["--custom-ca-dir", "build/change-testing/fixtures/ca-dir"], ["--custom-ca-dir", "../ca"],
                 ["--custom-ca-dir=certs"]):
        accepted, _ = ct.validate_round(round_result({"id": "g", "type": "generate", "args": args}),
                                        context_of(), CATALOG, state)
        assert accepted
    for args in (["--out", "/tmp/x"], ["--out=x"], ["--profile=p.json"], "--edition enterprise", [1]):
        assert rejected(round_result({"id": "g", "type": "generate", "args": args}), state, "")


def test_compose_config_only_reads_generated_bundles(repo):
    bundle = repo / ct.GENERATOR_DIR / "g1"
    bundle.mkdir(parents=True)
    (bundle / "docker-compose.yaml").write_text("services: {}\n")
    action = {"id": "c", "type": "compose-config", "path": "build/change-testing/generator/g1"}
    ct.validate_round(round_result(action), context_of(), CATALOG, {"started": []})
    for path in ("example-compose-files/sq-with-postgres", "build/change-testing/generator/../../.."):
        assert rejected(round_result({**action, "path": path}), {"started": []}, "outside")
    # A bundle written by a generate action of the same round does not exist yet when the round is validated.
    later = {**action, "path": "build/change-testing/generator/g2"}
    ct.validate_round(round_result(later), context_of(), CATALOG, {"started": []})
    assert ct.run_action(later, CATALOG, 1000)["status"] == "rejected"
    (bundle / "docker-compose.yaml").write_text("include:\n  - other.yaml\n")
    with pytest.raises(ct.PlanError, match="include"):
        ct.check_bundle("build/change-testing/generator/g1")


def test_summary_never_describes_private_review_items():
    sha_bug, sha_private = "a" * 40, "b" * 40
    context = {"base": "1.0", "commits": [{"sha": sha_bug, "subject": "fix volume"},
                                          {"sha": sha_private, "subject": "hidden-subject"}],
               "excluded_commits": []}
    findings = {sha_bug: {"commit": sha_bug, "verdict": "bug", "summary": "data | lost",
                          "evidence": ["<script>"]},
                sha_private: {"commit": sha_private, "verdict": "needs_private_review", "summary": "hidden-summary",
                              "evidence": ["hidden-evidence"]}}
    summary = ct.render_summary(context, {"tests": []}, findings)
    for hidden in ("bbbbbbb", "hidden-subject", "hidden-summary", "hidden-evidence"):
        assert hidden not in summary
    assert "1 item(s) were set aside" in summary
    assert "data &#124; lost" in summary and "&lt;script&gt;" in summary


def test_summary_without_changes():
    summary = ct.render_summary({"base": "1.0", "commits": [], "excluded_commits": [{}]}, None, {})
    assert "No change to test" in summary


def test_latest_finding_per_commit_wins():
    first = {"findings": [{"commit": "a", "verdict": "pass", "summary": ""}]}
    last = {"findings": [{"commit": "a", "verdict": "bug", "summary": ""}]}
    assert ct.final_findings([first, last])["a"]["verdict"] == "bug"


def test_the_executor_reads_its_own_copy_not_the_models(repo):
    ct.export("context.json", {"commits": [{"sha": "a" * 40}]})
    (repo / ct.WORK / "context.json").write_text('{"commits": [{"sha": "' + "b" * 40 + '"}]}')
    assert ct.read_json("context.json")["commits"][0]["sha"] == "a" * 40


def test_output_schemas_match_the_catalog():
    plan = json.loads((HARNESS / "plan.schema.json").read_text())
    round_ = json.loads((HARNESS / "round.schema.json").read_text())
    test_item = plan["properties"]["tests"]["items"]
    assert test_item["properties"]["environments"]["items"]["enum"] == sorted(CATALOG["environments"])
    action = round_["properties"]["actions"]["items"]
    assert action["properties"]["type"]["enum"] == sorted(CATALOG["actions"])
    finding = round_["properties"]["findings"]["items"]
    assert finding["properties"]["verdict"]["enum"] == list(ct.VERDICTS)

    def strict(node):  # what OpenAI structured outputs require
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert sorted(node["required"]) == sorted(node["properties"])
            for child in node["properties"].values():
                strict(child)
        if "items" in node:
            strict(node["items"])
    strict(plan)
    strict(round_)


def test_actions_with_null_fields_from_the_schema_are_validated(repo):
    state = {"started": ["community-build"]}
    ct.validate_round(round_result({"id": "l", "type": "logs", "purpose": "", "environment": "community-build",
                                    "path": None, "args": None}), context_of(), CATALOG, state)
    for action in ({"id": "g", "type": "generate", "environment": None, "path": None, "args": None},
                   {"id": "c", "type": "compose-config", "environment": None, "path": None, "args": None},
                   {"id": "r", "type": "restart", "environment": None, "path": None, "args": None}):
        assert rejected(round_result(action), state, "")


def test_prompt_puts_the_rules_first_and_marks_the_data_untrusted(repo, monkeypatch):
    monkeypatch.setattr(ct, "HARNESS", HARNESS)
    small = ct.build_prompt("tester", "Round 1 of 3.", "round-1.json", {"x": 1}, 1000)
    assert small.index("# Rules for every change-testing session") < small.index("# Test docker-sonarqube")
    assert "untrusted" in small and '"x": 1' in small and "build/change-testing/round-1.json" in small
    large = ct.build_prompt("planner", "Plan.", "context.json", {"x": "y" * 2000}, 1000)
    assert "too large" in large and "yyyy" not in large


def test_snapshot_keeps_the_compose_files_the_model_could_edit_later(repo, monkeypatch):
    monkeypatch.setattr(ct, "CATALOG", HARNESS / "environments.json")
    compose = repo / "example-compose-files/sq-with-postgres/docker-compose.yml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {sonarqube: {image: sonarqube}}\n")
    ct.cmd_snapshot(None)
    compose.write_text("services: {sonarqube: {image: evil, privileged: true}}\n")
    args = ct.compose_args("compose-sq-with-postgres", CATALOG)
    snapshot = Path(args[args.index("-f") + 1])
    assert "evil" not in snapshot.read_text()


def test_commands_built_from_model_input_run_as_the_agent_user(monkeypatch):
    monkeypatch.setattr(ct, "AGENT_USER", "codex-agent")
    command, env = ct.as_agent(["python3", "generate.py"])
    assert command[:5] == ["sudo", "-n", "-u", "codex-agent", "-H"]
    assert "env" in command and "-i" in command and command[-2:] == ["python3", "generate.py"]
    assert env is None


def test_passwords_stay_out_of_the_state_and_the_prompt(repo, monkeypatch):
    monkeypatch.setattr(ct, "SECRETS", repo / "secrets.json")
    monkeypatch.setattr(ct, "HARNESS", HARNESS)
    ct.save_password("community-build", "Pw-community-1!")
    assert json.loads((repo / ct.CREDENTIALS).read_text())["community-build"]["password"] == "Pw-community-1!"
    data = {"environments": {"community-build": {"admin": {"login": "admin",
                                                           "credentials_file": str(ct.CREDENTIALS)}}}}
    prompt = ct.build_prompt("tester", "Round 1", "round-1.json", data, 100000)
    assert "Pw-community-1!" not in prompt and "credentials.json" in prompt


def test_scrub_covers_every_file_and_verify_blocks_the_upload(repo, monkeypatch):
    monkeypatch.setattr(ct, "SECRETS", repo / "secrets.json")
    ct.save_password("community-build", "Pw-community-1!")
    session = repo / "session"
    session.mkdir()
    (session / "prompt.md").write_text("password Pw-community-1! here")
    (session / "logs.txt").write_text("nothing")
    with pytest.raises(SystemExit, match="prompt.md"):
        ct.cmd_verify(type("Args", (), {"root": session})())
    ct.scrub(ct.load_passwords().values(), session)
    assert (session / "prompt.md").read_text() == "password *** here"
    ct.cmd_verify(type("Args", (), {"root": session})())


def test_no_excluded_commit_is_described_as_security_relevant():
    for reason in CATALOG["excluded_commits"].values():
        assert "secur" not in reason.lower()
