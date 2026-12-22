"""Resolves the release candidates of each line, plans the jobs and builds the images with a stand-in docker."""
import http.server
import importlib.util
import io
import json
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("prerelease", Path(__file__).parents[1] / "prerelease.py")
prerelease = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prerelease)

REPO_ROOT = Path(__file__).parents[4]
SHA = {"SonarSource/docker-sonarqube": "d" * 40, "SonarSource/helm-chart-sonarqube": "c" * 40}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ARTIFACTORY_URL", "https://repox.example/artifactory")
    monkeypatch.setenv("ARTIFACTORY_ACCESS_TOKEN", "secret-token")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def fake_repox(zips):
    """post() answering AQL queries from {(build name, branch, folder): version or versions, newest first}."""
    queries = []

    def post(url, data=None, headers=None):
        assert url == "https://repox.example/artifactory/api/search/aql"
        assert headers["Authorization"] == "Bearer secret-token"
        query = data.decode()
        queries.append(query)
        criteria = json.loads(query[len("items.find("):query.index(").include")])
        folder = criteria["path"]["$match"][:-2]
        key = (criteria["artifact.module.build.name"],
               criteria["artifact.module.build.@buildInfo.env.GITHUB_REF_NAME"], folder)
        versions = zips.get(key) or []
        versions = [versions] if isinstance(versions, str) else versions
        name = folder.rsplit("/", 1)[1]
        repo = "sonarsource-public-builds" if name == "sonar-application" else "sonarsource-private-builds"
        return json.dumps({"results": [{"repo": repo, "path": f"{folder}/{version}", "name": f"{name}-{version}.zip"}
                                       for version in versions]}).encode()

    post.queries = queries
    return post


def fake_github(url, headers=None):
    repository, ref = url.split("/repos/")[1].split("/commits/")
    return json.dumps({"sha": SHA[repository], "ref": ref}).encode()


def zips_for(branch, number, community=True):
    sqs = "2027.1.0" if branch == "master" else f"{branch[len('branch-'):]}.7"
    zips = {
        ("sonar-enterprise-sqs", branch, "com/sonarsource/sonarqube/sonarqube-developer"): f"{sqs}.{number}",
        ("sonar-enterprise-sqs", branch, "com/sonarsource/sonarqube/sonarqube-enterprise"): f"{sqs}.{number}",
        ("sonar-enterprise-sqs", branch, "com/sonarsource/sonarqube/sonarqube-datacenter"): f"{sqs}.{number}",
    }
    if community:
        zips[("sonar-enterprise-sqcb", branch, "org/sonarsource/sonarqube/sonar-application")] = f"27.1.0.{number}"
    return zips


# --- lines and queries ---------------------------------------------------------------------------

@pytest.mark.parametrize("line,branch", [("master", "master"), ("release/2026.5", "branch-2026.5"),
                                         ("release/2025.4", "branch-2025.4")])
def test_a_line_maps_to_its_sonarqube_branch(line, branch):
    assert prerelease.sonar_branch(line) == branch


@pytest.mark.parametrize("line", ["main", "release/2026", "release/2026.5-azure", "branch-2026.5", ""])
def test_other_lines_are_refused(line):
    with pytest.raises(prerelease.PrereleaseError, match="not a supported line"):
        prerelease.sonar_branch(line)


def test_the_query_asks_for_the_newest_zips_that_passed_qa_in_the_exact_folder():
    query = prerelease.aql_query("enterprise", "branch-2026.1")
    criteria = json.loads(query[len("items.find("):query.index(").include")])
    assert criteria == {
        "artifact.module.build.name": "sonar-enterprise-sqs",
        "artifact.module.build.@buildInfo.env.GITHUB_REF_NAME": "branch-2026.1",
        "path": {"$match": "com/sonarsource/sonarqube/sonarqube-enterprise/*"},
        "name": {"$match": "sonarqube-enterprise-*.zip"},
        "artifact.module.build.promotion.status": "it-passed",
    }
    assert query.endswith(f'.sort({{"$desc":["created"]}}).limit({prerelease.CANDIDATES})')


def test_a_given_build_replaces_the_qa_filter():
    query = prerelease.aql_query("community", "master", "137309")
    criteria = json.loads(query[len("items.find("):query.index(").include")])
    assert criteria["name"] == {"$match": "sonar-application-*.137309.zip"}
    assert criteria["artifact.module.build.name"] == "sonar-enterprise-sqcb"
    assert "artifact.module.build.promotion.status" not in criteria
    assert query.endswith(".limit(1)")


@pytest.mark.parametrize("url,expected", [("https://repox.example/artifactory", "https://repox.example/artifactory"),
                                          ("https://repox.example/artifactory/", "https://repox.example/artifactory"),
                                          ("https://repox.example/repox", "https://repox.example/repox")])
def test_the_artifactory_url_is_used_as_vault_gives_it(monkeypatch, url, expected):
    monkeypatch.setenv("ARTIFACTORY_URL", url)
    assert prerelease.artifactory_url() == expected


def test_a_missing_artifactory_url_stops_before_any_request(monkeypatch):
    monkeypatch.delenv("ARTIFACTORY_URL")
    with pytest.raises(prerelease.PrereleaseError, match="ARTIFACTORY_URL is not set"):
        prerelease.find_zips("developer", "master", post=lambda *a, **k: pytest.fail("no request expected"))


def test_a_missing_token_stops_before_any_request(monkeypatch):
    monkeypatch.delenv("ARTIFACTORY_ACCESS_TOKEN")
    with pytest.raises(prerelease.PrereleaseError, match="ARTIFACTORY_ACCESS_TOKEN"):
        prerelease.find_zips("developer", "master", post=lambda *a, **k: pytest.fail("no request expected"))


# --- resolve -------------------------------------------------------------------------------------

def test_master_gets_every_edition_and_the_commits_of_its_dockerfiles_and_chart():
    post = fake_repox(zips_for("master", "137309"))
    bom = prerelease.resolve(["master"], tooling_sha="t" * 40, post=post, get=fake_github)
    assert bom["tooling_sha"] == "t" * 40
    [entry] = bom["lines"]
    assert entry["sonar_branch"] == "master"
    assert entry["docker_sha"] == "d" * 40 and entry["chart_sha"] == "c" * 40
    assert entry["builds"] == {
        "developer": {"version": "2027.1.0.137309", "path": "sonarsource-private-builds/com/sonarsource/sonarqube/sonarqube-developer/2027.1.0.137309/sonarqube-developer-2027.1.0.137309.zip"},
        "enterprise": {"version": "2027.1.0.137309", "path": "sonarsource-private-builds/com/sonarsource/sonarqube/sonarqube-enterprise/2027.1.0.137309/sonarqube-enterprise-2027.1.0.137309.zip"},
        "datacenter": {"version": "2027.1.0.137309", "path": "sonarsource-private-builds/com/sonarsource/sonarqube/sonarqube-datacenter/2027.1.0.137309/sonarqube-datacenter-2027.1.0.137309.zip"},
        "community": {"version": "27.1.0.137309", "path": "sonarsource-public-builds/org/sonarsource/sonarqube/sonar-application/27.1.0.137309/sonar-application-27.1.0.137309.zip"},
    }


def test_a_release_line_skips_community_build_even_when_its_branch_has_one():
    post = fake_repox(zips_for("branch-2026.5", "136938", community=True))
    bom = prerelease.resolve(["release/2026.5"], post=post, get=fake_github)
    assert sorted(bom["lines"][0]["builds"]) == ["datacenter", "developer", "enterprise"]
    assert not any("sonar-enterprise-sqcb" in query for query in post.queries)


def test_several_lines_are_resolved_in_order():
    zips = {**zips_for("master", "137309"), **zips_for("branch-2026.1", "136923", community=False)}
    bom = prerelease.resolve(["master", "release/2026.1"], post=fake_repox(zips), get=fake_github)
    assert [entry["line"] for entry in bom["lines"]] == ["master", "release/2026.1"]


def unresolved(lines, zips):
    bom = prerelease.resolve(lines, post=fake_repox(zips), get=fake_github)
    return {entry["line"]: entry["error"] for entry in bom["unresolved"]}


def test_master_without_a_community_build_is_unresolved():
    zips = zips_for("master", "137309", community=False)
    assert unresolved(["master"], zips) == {"master": "no community zip on master that passed QA"}


def test_a_missing_commercial_edition_is_unresolved():
    zips = zips_for("branch-2025.4", "136828", community=False)
    del zips[("sonar-enterprise-sqs", "branch-2025.4", "com/sonarsource/sonarqube/sonarqube-enterprise")]
    assert unresolved(["release/2025.4"], zips) == {"release/2025.4": "no enterprise zip on branch-2025.4 that passed QA"}


def test_a_line_without_a_build_does_not_stop_the_other_lines():
    zips = {**zips_for("master", "137309"), **zips_for("branch-2026.1", "136923", community=False)}
    bom = prerelease.resolve(["master", "release/2025.4", "release/2026.1"], post=fake_repox(zips), get=fake_github)
    assert [entry["line"] for entry in bom["lines"]] == ["master", "release/2026.1"]
    assert bom["unresolved"] == [{"line": "release/2025.4", "error": "no developer zip on branch-2025.4 that passed QA"}]


@pytest.mark.parametrize("failure,message", [
    (prerelease.PrereleaseError("POST https://repox.example/artifactory/api/search/aql: HTTP 401"), "HTTP 401"),
    (None, "ARTIFACTORY_ACCESS_TOKEN is not set"),
], ids=["refused", "no token"])
def test_an_error_other_than_a_missing_build_stops_the_run(monkeypatch, failure, message):
    def post(url, data=None, headers=None):
        raise failure
    if failure is None:
        monkeypatch.delenv("ARTIFACTORY_ACCESS_TOKEN")
    with pytest.raises(prerelease.PrereleaseError, match=message):
        prerelease.resolve(["master", "release/2026.1"], post=post, get=fake_github)


def test_an_unsupported_line_still_stops_the_run():
    with pytest.raises(prerelease.PrereleaseError, match="'main' is not a supported line"):
        prerelease.resolve(["master", "main"], post=lambda *a, **k: pytest.fail("no request expected"), get=fake_github)


def test_editions_without_a_shared_build_fail():
    zips = zips_for("master", "137309")
    zips[("sonar-enterprise-sqs", "master", "com/sonarsource/sonarqube/sonarqube-datacenter")] = "2027.1.0.137308"
    assert unresolved(["master"], zips) == {
        "master": "master: no build that passed QA has every edition "
                  "(newest: developer 137309, enterprise 137309, datacenter 137308, community 137309)"}


def test_a_community_build_promoted_later_uses_the_newest_build_every_edition_has():
    zips = {key: [version, version.rsplit(".", 1)[0] + ".137308"] for key, version in zips_for("master", "137309").items()}
    zips[("sonar-enterprise-sqcb", "master", "org/sonarsource/sonarqube/sonar-application")] = ["27.1.0.137308", "27.1.0.137307"]
    bom = prerelease.resolve(["master"], post=fake_repox(zips), get=fake_github)
    assert {e: b["version"] for e, b in bom["lines"][0]["builds"].items()} == {
        "developer": "2027.1.0.137308", "enterprise": "2027.1.0.137308", "datacenter": "2027.1.0.137308",
        "community": "27.1.0.137308"}


def test_a_promotion_between_two_queries_does_not_split_the_editions():
    zips = zips_for("master", "137309")
    for key in [k for k in zips if k[2].endswith(("sonarqube-enterprise", "sonarqube-datacenter"))]:
        zips[key] = ["2027.1.0.137310", zips[key]]
    zips[("sonar-enterprise-sqcb", "master", "org/sonarsource/sonarqube/sonar-application")] = ["27.1.0.137310", "27.1.0.137309"]
    bom = prerelease.resolve(["master"], post=fake_repox(zips), get=fake_github)
    assert {b["version"].rsplit(".", 1)[1] for b in bom["lines"][0]["builds"].values()} == {"137309"}


def test_a_given_build_is_looked_up_on_its_line_only():
    post = fake_repox(zips_for("master", "137000"))
    prerelease.resolve(["master"], build="137000", post=post, get=fake_github)
    assert all(".137000.zip" in query and "it-passed" not in query for query in post.queries)
    with pytest.raises(prerelease.PrereleaseError, match="one line only"):
        prerelease.resolve(["master", "release/2026.5"], build="137000", post=post, get=fake_github)
    with pytest.raises(prerelease.PrereleaseError, match="not a build number"):
        prerelease.resolve(["master"], build="2027.1.0.137000", post=post, get=fake_github)


def test_the_github_token_is_sent_when_set(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    seen = {}

    def get(url, headers=None):
        seen.update(url=url, headers=headers)
        return b'{"sha": "abc"}'

    assert prerelease.commit_sha("SonarSource/docker-sonarqube", "release/2026.5", get) == "abc"
    assert seen["url"] == "https://api.github.com/repos/SonarSource/docker-sonarqube/commits/release/2026.5"
    assert seen["headers"]["Authorization"] == "Bearer gh-token"


# --- matrix --------------------------------------------------------------------------------------

def two_line_bom():
    zips = {**zips_for("master", "137309"), **zips_for("branch-2026.5", "136938", community=False)}
    return prerelease.resolve(["master", "release/2026.5"], tooling_sha="t" * 40, post=fake_repox(zips), get=fake_github)


def test_docker_jobs_cover_each_edition_on_both_architectures():
    jobs, skipped = prerelease.matrix(two_line_bom(), "docker")
    include = jobs["include"]
    assert skipped == 0
    assert len(include) == (4 + 3) * 2
    dce = [j for j in include if j["edition"] == "datacenter"]
    assert {j["test"] for j in dce} == {"docker-compose"}
    assert {j["test"] for j in include if j["edition"] != "datacenter"} == {"docker"}
    first = include[0]
    assert first == {
        "line": "master", "edition": "developer", "arch": "amd64", "test": "docker",
        "version": "2027.1.0.137309", "docker_sha": "d" * 40,
        "zip": "sonarsource-private-builds/com/sonarsource/sonarqube/sonarqube-developer/2027.1.0.137309/sonarqube-developer-2027.1.0.137309.zip",
        "key": "prerelease-docker-master-developer-amd64-2027.1.0.137309-dddddddddddd-tttttttttttt",
    }
    assert {j["key"] for j in include if j["line"] == "release/2026.5"} >= {
        "prerelease-docker-release-2026.5-enterprise-arm64-2026.5.7.136938-dddddddddddd-tttttttttttt"}


def test_jobs_that_already_passed_are_skipped():
    bom = two_line_bom()
    all_jobs, _ = prerelease.matrix(bom, "docker")
    done = [j["key"] for j in all_jobs["include"] if j["line"] == "release/2026.5"]
    jobs, skipped = prerelease.matrix(bom, "docker", done + ["prerelease-docker-unrelated"])
    assert skipped == 6
    assert {j["line"] for j in jobs["include"]} == {"master"}


def test_a_new_build_or_a_new_dockerfile_commit_runs_again():
    bom = two_line_bom()
    done = [j["key"] for j in prerelease.matrix(bom, "docker")[0]["include"]]
    bom["lines"][0]["builds"]["developer"]["version"] = "2027.1.0.137400"
    bom["lines"][1]["docker_sha"] = "e" * 40
    jobs, _ = prerelease.matrix(bom, "docker", done)
    assert {(j["line"], j["edition"]) for j in jobs["include"]} == {
        ("master", "developer"), ("release/2026.5", "developer"), ("release/2026.5", "enterprise"),
        ("release/2026.5", "datacenter")}


@pytest.mark.parametrize("kind", ["docker", "helm"])
def test_a_new_tooling_commit_runs_every_job_again(kind):
    bom = two_line_bom()
    done = [j["key"] for j in prerelease.matrix(bom, kind)[0]["include"]]
    assert prerelease.matrix(bom, kind, done)[0]["include"] == []
    bom["tooling_sha"] = "u" * 40
    jobs, skipped = prerelease.matrix(bom, kind, done)
    assert skipped == 0 and len(jobs["include"]) == len(done)


def test_helm_jobs_are_one_per_chart_with_the_images_it_needs():
    jobs, _ = prerelease.matrix(two_line_bom(), "helm")
    by_job = {(j["line"], j["chart"]): j for j in jobs["include"]}
    assert set(by_job) == {("master", "sonarqube"), ("master", "sonarqube-dce"),
                           ("release/2026.5", "sonarqube"), ("release/2026.5", "sonarqube-dce")}
    assert sorted(by_job[("master", "sonarqube")]["builds"]) == ["community", "developer", "enterprise"]
    assert sorted(by_job[("release/2026.5", "sonarqube")]["builds"]) == ["developer", "enterprise"]
    assert sorted(by_job[("master", "sonarqube-dce")]["builds"]) == ["datacenter"]
    assert by_job[("master", "sonarqube-dce")]["key"] == (
        "prerelease-helm-master-sonarqube-dce-datacenter2027.1.0.137309-dddddddddddd-cccccccccccc-tttttttttttt")


def test_an_unknown_kind_fails():
    with pytest.raises(prerelease.PrereleaseError, match="unknown kind"):
        prerelease.matrix(two_line_bom(), "compose")


# --- Dockerfile patch ----------------------------------------------------------------------------

DOCKERFILES = sorted((REPO_ROOT / "commercial-editions").rglob("Dockerfile")) + [REPO_ROOT / "community-build/Dockerfile"]


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_every_dockerfile_downloads_the_zip_over_http_and_nothing_else_changes(path):
    original = path.read_text()
    patched = prerelease.patch_dockerfile(original)
    changed = [(a, b) for a, b in zip(original.splitlines(), patched.splitlines()) if a != b]
    assert len(original.splitlines()) == len(patched.splitlines())
    assert len(changed) == 2
    for before, after in changed:
        assert 'curl --proto "=https" --fail' in before and "${SONARQUBE_ZIP_URL}" in before
        assert after == before.replace('--proto "=https" ', "")
    assert "gpg --batch --verify sonarqube.zip.asc sonarqube.zip" in patched


@pytest.mark.parametrize("text", [
    "RUN curl --proto '=https' --fail -o sonarqube.zip \"${SONARQUBE_ZIP_URL}\"\n",
    "RUN wget -O sonarqube.zip \"${SONARQUBE_ZIP_URL}\" && wget \"${SONARQUBE_ZIP_URL}.asc\"\n",
    'RUN curl --proto "=https" --fail -o sonarqube.zip "${SONARQUBE_ZIP_URL}"\n',
    "FROM scratch\n",
])
def test_a_dockerfile_that_downloads_the_zip_differently_is_refused(text):
    with pytest.raises(prerelease.PrereleaseError, match="no longer downloads the zip"):
        prerelease.patch_dockerfile(text)


# The release/2025.4 Dockerfiles: the zip and its .asc are downloaded without --proto, so plain HTTP already works.
DOWNLOAD_WITHOUT_PROTO = (
    "    cd /opt; \\\n"
    '    curl --fail --location --output sonarqube.zip --silent --show-error "${SONARQUBE_ZIP_URL}"; \\\n'
    '    curl --fail --location --output sonarqube.zip.asc --silent --show-error "${SONARQUBE_ZIP_URL}.asc"; \\\n'
    "    gpg --batch --verify sonarqube.zip.asc sonarqube.zip; \\\n"
)


def test_a_dockerfile_whose_zip_downloads_have_no_protocol_restriction_is_kept_as_it_is():
    assert prerelease.patch_dockerfile(DOWNLOAD_WITHOUT_PROTO) == DOWNLOAD_WITHOUT_PROTO


def test_only_the_zip_downloads_that_restrict_the_protocol_are_patched():
    mixed = DOWNLOAD_WITHOUT_PROTO.replace('curl --fail --location --output sonarqube.zip --silent',
                                           'curl --proto "=https" --fail --location --output sonarqube.zip --silent')
    assert mixed != DOWNLOAD_WITHOUT_PROTO
    assert prerelease.patch_dockerfile(mixed) == DOWNLOAD_WITHOUT_PROTO


@pytest.mark.parametrize("text", [
    'RUN curl --fail --location -o sonarqube.zip "${SONARQUBE_ZIP_URL}"\n',
    'RUN curl --fail -o sonarqube.zip.asc "${SONARQUBE_ZIP_URL}.asc"\n',
])
def test_a_dockerfile_without_both_zip_downloads_is_refused_with_or_without_the_protocol_restriction(text):
    with pytest.raises(prerelease.PrereleaseError, match="no longer downloads the zip"):
        prerelease.patch_dockerfile(text)


# --- build, with a stand-in Artifactory and docker ----------------------------------------------

@pytest.fixture
def repox(tmp_path, monkeypatch):
    """A local server answering only requests with the right token, from tmp_path/repox."""
    root = tmp_path / "repox"
    root.mkdir()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer secret-token":
                self.send_error(401)
                return
            self.path = self.path[len("/artifactory"):]
            super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ARTIFACTORY_URL", f"http://127.0.0.1:{server.server_port}/artifactory")
    yield root
    server.shutdown()


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """A docker on PATH that logs its calls; `docker build` saves the Dockerfile it was given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    script = bin_dir / "docker"
    script.write_text(f"""#!/usr/bin/env bash
echo "$*" >> {log}
case "$1" in
  run) [[ -z "$FAIL_RUN" ]] || {{ echo "$FAIL_RUN" >&2; exit 125; }}; echo server-id ;;
  inspect) echo "${{INSPECT_IP-172.17.0.9}}" ;;
  build) ctx="${{@: -1}}"; cp "$ctx/Dockerfile" "{tmp_path}/built-$(basename "$ctx").Dockerfile"; [[ -z "$FAIL_BUILD" ]] ;;
esac
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def publish(root, path, content=b"zip bytes"):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    (root / f"{path}.asc").write_bytes(b"signature")


DCE_ZIP = "sonarsource-private-builds/com/sonarsource/sonarqube/sonarqube-datacenter/2027.1.0.137309/sonarqube-datacenter-2027.1.0.137309.zip"


def test_data_center_builds_app_and_search_from_one_download(repox, docker, tmp_path):
    publish(repox, DCE_ZIP)
    work = tmp_path / "work"
    images = prerelease.build("datacenter", "2027.1.0.137309", DCE_ZIP, REPO_ROOT, "sq-pre:2027.1.0.137309-datacenter", work)

    assert images == ["sq-pre:2027.1.0.137309-datacenter-app", "sq-pre:2027.1.0.137309-datacenter-search"]
    assert (work / "sonarqube-datacenter-2027.1.0.137309.zip").read_bytes() == b"zip bytes"
    assert (work / "sonarqube-datacenter-2027.1.0.137309.zip.asc").read_bytes() == b"signature"
    calls = docker.read_text().splitlines()
    assert calls[0].startswith("run --detach --rm --volume ") and calls[0].endswith(f"{prerelease.ZIP_SERVER_IMAGE} httpd -f -p 8000 -h /srv")
    assert calls[1] == "inspect --format {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}} server-id"
    builds = [c for c in calls if c.startswith("build ")]
    assert len(builds) == 2
    for call in builds:
        assert "--build-arg SONARQUBE_VERSION=2027.1.0.137309" in call
        assert "--build-arg SONARQUBE_ZIP_URL=http://172.17.0.9:8000/sonarqube-datacenter-2027.1.0.137309.zip" in call
    assert calls[-1] == "rm --force server-id"
    for node in ("app", "search"):
        built = (tmp_path / f"built-context-{node}.Dockerfile").read_text()
        assert '--proto "=https"' not in "\n".join(l for l in built.splitlines() if "SONARQUBE_ZIP_URL}" in l)
    assert '--proto "=https"' in (REPO_ROOT / "commercial-editions/datacenter/app/Dockerfile").read_text(), "the checkout stays untouched"


def test_the_zip_server_is_removed_when_a_build_fails(repox, docker, tmp_path, monkeypatch):
    monkeypatch.setenv("FAIL_BUILD", "1")
    publish(repox, DCE_ZIP)
    with pytest.raises(Exception):
        prerelease.build("datacenter", "2027.1.0.137309", DCE_ZIP, REPO_ROOT, "sq-pre:x", tmp_path / "work")
    assert docker.read_text().splitlines()[-1] == "rm --force server-id"


def test_a_zip_server_without_an_ip_address_fails_before_any_build(repox, docker, tmp_path, monkeypatch):
    monkeypatch.setenv("INSPECT_IP", "")
    publish(repox, DCE_ZIP)
    with pytest.raises(prerelease.PrereleaseError, match="could not read the IP address of the zip server server-id"):
        prerelease.build("datacenter", "2027.1.0.137309", DCE_ZIP, REPO_ROOT, "sq-pre:x", tmp_path / "work")
    calls = docker.read_text().splitlines()
    assert not any(c.startswith("build ") for c in calls)
    assert calls[-1] == "rm --force server-id"


def test_a_line_without_the_edition_dockerfile_fails(repox, docker, tmp_path):
    zip_path = "sonarsource-public-builds/org/sonarsource/sonarqube/sonar-application/27.1.0.1/sonar-application-27.1.0.1.zip"
    publish(repox, zip_path)
    empty = tmp_path / "release-2026.1"
    empty.mkdir()
    with pytest.raises(prerelease.PrereleaseError, match="community-build/Dockerfile not found"):
        prerelease.build("community", "27.1.0.1", zip_path, empty, "sq-pre:x", tmp_path / "work")
    assert docker.read_text().splitlines()[-1] == "rm --force server-id"


def test_a_download_without_the_token_fails(repox, docker, tmp_path, monkeypatch):
    publish(repox, DCE_ZIP)
    monkeypatch.setenv("ARTIFACTORY_ACCESS_TOKEN", "wrong")
    with pytest.raises(prerelease.PrereleaseError, match=r"^GET \S+: HTTP 401$"):
        prerelease.download(f"{prerelease.artifactory_url()}/{DCE_ZIP}", tmp_path / "z.zip",
                            prerelease.artifactory_headers(), retries=1)


def test_a_refused_download_names_artifactory_s_message(monkeypatch, tmp_path):
    body = io.BytesIO(b'{"errors": [{"status": 403, "message": "Forbidden by policy"}]}')
    error = prerelease.urllib.error.HTTPError("https://repox.example", 403, "error", {}, body)
    monkeypatch.setattr(prerelease.urllib.request, "urlopen", Answers(error))
    with pytest.raises(prerelease.PrereleaseError, match="^GET https://repox.example/z.zip: HTTP 403: Forbidden by policy$"):
        prerelease.download("https://repox.example/z.zip", tmp_path / "z.zip", {})


def test_a_refused_download_is_not_retried(repox, tmp_path, monkeypatch):
    publish(repox, DCE_ZIP)
    monkeypatch.setenv("ARTIFACTORY_ACCESS_TOKEN", "wrong")
    sleeps = []
    monkeypatch.setattr(prerelease.time, "sleep", sleeps.append)
    with pytest.raises(prerelease.PrereleaseError, match="HTTP 401$"):
        prerelease.download(f"{prerelease.artifactory_url()}/{DCE_ZIP}", tmp_path / "z.zip", prerelease.artifactory_headers())
    assert sleeps == []


class Answers:
    """urlopen() giving each answer in turn: an exception to raise, or a body whose read() returns it or raises it."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def __call__(self, request, timeout):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception) and not isinstance(answer, TimeoutError):
            raise answer

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                if isinstance(answer, TimeoutError):
                    raise answer
                return answer
        return Response()


def http_error(code):
    return prerelease.urllib.error.HTTPError("https://repox.example", code, "error", {}, None)


@pytest.mark.parametrize("first", [http_error(429), http_error(503), TimeoutError("timed out"),
                                   prerelease.urllib.error.URLError("connection refused")],
                         ids=["429", "503", "read timeout", "network"])
def test_requests_are_retried_on_errors_that_may_pass(monkeypatch, first):
    urlopen = Answers(first, b"ok")
    monkeypatch.setattr(prerelease.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(prerelease.time, "sleep", lambda seconds: None)
    assert prerelease.http("https://repox.example/api", data=b"q") == b"ok"
    assert urlopen.calls == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_requests_are_not_retried_on_other_http_errors(monkeypatch, code):
    urlopen = Answers(http_error(code), b"ok")
    monkeypatch.setattr(prerelease.urllib.request, "urlopen", urlopen)
    with pytest.raises(prerelease.PrereleaseError, match=f"POST https://repox.example/api: HTTP {code}"):
        prerelease.http("https://repox.example/api", data=b"q")
    assert urlopen.calls == 1


def test_an_http_error_names_artifactory_s_message(monkeypatch):
    body = io.BytesIO(b'{"errors": [{"status": 404, "message": "Not Found"}]}')
    error = prerelease.urllib.error.HTTPError("https://repox.example", 404, "error", {}, body)
    monkeypatch.setattr(prerelease.urllib.request, "urlopen", Answers(error))
    with pytest.raises(prerelease.PrereleaseError, match="POST https://repox.example/api: HTTP 404: Not Found$"):
        prerelease.http("https://repox.example/api", data=b"q")


def test_an_http_error_with_a_truncated_body_names_its_status(monkeypatch):
    class Truncated(io.BytesIO):
        def read(self, *args):
            raise prerelease.HTTPException("IncompleteRead(3 bytes read)")
    error = prerelease.urllib.error.HTTPError("https://repox.example", 502, "error", {}, Truncated())
    monkeypatch.setattr(prerelease.urllib.request, "urlopen", Answers(error))
    with pytest.raises(prerelease.PrereleaseError, match="POST https://repox.example/api: HTTP 502$"):
        prerelease.http("https://repox.example/api", data=b"q", retries=1)


def test_a_complete_download_is_kept_and_a_changed_one_replaced(repox, tmp_path):
    publish(repox, DCE_ZIP, b"12345")
    url = f"{prerelease.artifactory_url()}/{DCE_ZIP}"
    target = tmp_path / "z.zip"
    target.write_bytes(b"abcde")
    prerelease.download(url, target, prerelease.artifactory_headers())
    assert target.read_bytes() == b"abcde", "same size: kept"
    target.write_bytes(b"abc")
    prerelease.download(url, target, prerelease.artifactory_headers())
    assert target.read_bytes() == b"12345"
    assert not (tmp_path / "z.zip.part").exists()


# --- command line --------------------------------------------------------------------------------

def test_resolve_and_matrix_write_their_outputs(tmp_path, monkeypatch):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(prerelease, "http", lambda url, data=None, headers=None: (
        fake_repox(zips_for("master", "137309"))(url, data, headers) if data else fake_github(url, headers)))
    bom_file = tmp_path / "bom.json"
    assert prerelease.main(["resolve", "--lines", "master", "--tooling-sha", "t" * 40, "--output", str(bom_file)]) == 0
    bom = json.loads(bom_file.read_text())
    assert bom["lines"][0]["builds"]["community"]["version"] == "27.1.0.137309"
    done = tmp_path / "done.txt"
    done.write_text("prerelease-docker-master-developer-amd64-2027.1.0.137309-dddddddddddd-tttttttttttt\n")
    assert prerelease.main(["matrix", "--bom", str(bom_file), "--kind", "docker", "--done", str(done)]) == 0
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert json.loads(outputs["bom"]) == bom
    assert outputs["count"] == "7"
    assert outputs["unresolved"] == ""
    assert len(json.loads(outputs["matrix"])["include"]) == 7


def test_a_line_without_a_build_is_an_annotation_and_an_output(tmp_path, monkeypatch, capsys):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(prerelease, "http", lambda url, data=None, headers=None: (
        fake_repox(zips_for("master", "137309"))(url, data, headers) if data else fake_github(url, headers)))
    assert prerelease.main(["resolve", "--lines", "master,release/2025.4", "--output", str(tmp_path / "bom.json")]) == 0
    assert "::error::release/2025.4: no developer zip on branch-2025.4 that passed QA" in capsys.readouterr().out
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["unresolved"] == "release/2025.4"
    assert [entry["line"] for entry in json.loads(outputs["bom"])["lines"]] == ["master"]


def test_errors_are_reported_as_github_annotations(capsys):
    assert prerelease.main(["resolve", "--lines", "main", "--output", "/dev/null"]) == 1
    assert "::error::'main' is not a supported line" in capsys.readouterr().out


def test_a_multi_line_error_is_one_annotation(monkeypatch, capsys):
    def refused(url, data=None, headers=None):
        raise prerelease.PrereleaseError("POST https://repox.example/api: HTTP 400: Failed to parse query\nat 100%")
    monkeypatch.setattr(prerelease, "http", refused)
    assert prerelease.main(["resolve", "--lines", "master", "--output", "/dev/null"]) == 1
    [annotation] = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error::")]
    assert annotation == "::error::POST https://repox.example/api: HTTP 400: Failed to parse query%0Aat 100%25"


def test_a_failed_docker_command_is_reported_with_its_error(repox, docker, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAIL_RUN", "toomanyrequests: You have reached your pull rate limit")
    publish(repox, DCE_ZIP)
    assert prerelease.main(["build", "--edition", "datacenter", "--version", "2027.1.0.137309", "--zip", DCE_ZIP,
                            "--dockerfiles", str(REPO_ROOT), "--image", "sq-pre:x", "--work", str(tmp_path / "work")]) == 1
    [annotation] = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error::")]
    assert annotation.startswith("::error::docker run --detach --rm --volume ")
    assert annotation.endswith("exited with 125: toomanyrequests: You have reached your pull rate limit")


def test_the_failure_message_names_the_failed_jobs(tmp_path, monkeypatch):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    jobs = tmp_path / "jobs.jsonl"
    jobs.write_text("\n".join(json.dumps(j) for j in [
        {"name": "Resolve the release candidates", "conclusion": "success"},
        {"name": "Test master developer 2027.1.0.137309 (arm64)", "conclusion": "failure"},
        {"name": "Test release/2026.1 datacenter 2026.1.10.136923 (amd64)", "conclusion": "failure"},
        {"name": "Test master enterprise 2027.1.0.137309 (amd64)", "conclusion": "skipped"},
    ]) + "\n")
    assert prerelease.main(["failures", "--jobs", str(jobs), "--run-url", "https://github.com/o/r/actions/runs/1"]) == 0
    message = json.loads(output.read_text().split("=", 1)[1])
    assert message == ("Pre-release tests failed:\n"
                       "• Test master developer 2027.1.0.137309 (arm64)\n"
                       "• Test release/2026.1 datacenter 2026.1.10.136923 (amd64)\n"
                       "https://github.com/o/r/actions/runs/1")


def step_script(workflow, step_name):
    """The `run:` block of the named step, as the runner gets it."""
    lines = (REPO_ROOT / ".github/workflows" / workflow).read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"name: {step_name}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip()) + 2
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body).strip() + "\n"


# Stands in for `gh api`: accepts only the flags gh api has, as gh does, and prints the jobs
# the way `--jq '.jobs[] | {...}'` does, one compact JSON object per line.
FAKE_GH = """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
assert args[0] == "api", args
args = args[1:]
known_with_value = {"--jq", "-q", "--method", "-X", "--header", "-H", "--field", "-F", "--raw-field", "-f"}
known = {"--paginate", "--silent", "--slurp", "--include", "-i", "--verbose"}
i = 0
while i < len(args):
    arg = args[i]
    if arg in known_with_value:
        i += 2
        continue
    if arg.startswith("-") and arg not in known:
        sys.stderr.write(f"unknown shorthand flag: '{arg.lstrip('-')}' in {arg}\\n")
        sys.exit(1)
    i += 1
sys.stdout.write(open(sys.argv[0] + ".jobs").read())
"""


def test_the_collect_step_of_the_workflow_lists_the_failed_jobs(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    (bin_dir / "gh.jobs").write_text("\n".join(json.dumps(j, separators=(",", ":")) for j in [
        {"name": "Resolve the release candidates", "conclusion": "success"},
        {"name": "Test release/2025.4 developer 2025.4.13.137581 (amd64)", "conclusion": "failure"},
        {"name": "Test master developer 2027.1.0.137601 (amd64)", "conclusion": "success"},
    ]) + "\n")
    output = tmp_path / "github_output"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path),
           "GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1",
           "GH_TOKEN": "x", "RUN_URL": "https://github.com/o/r/actions/runs/1"}
    script = tmp_path / "step.sh"
    script.write_text(step_script("prerelease.yml", "Name the failed jobs"))
    result = subprocess.run(["bash", "-e", str(script)], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    message = json.loads(output.read_text().split("=", 1)[1])
    assert message == ("Pre-release tests failed:\n"
                       "• Test release/2025.4 developer 2025.4.13.137581 (amd64)\n"
                       "https://github.com/o/r/actions/runs/1")


def test_a_failure_outside_the_jobs_still_gets_a_message():
    assert "a setup step did" in prerelease.failure_message([{"name": "x", "conclusion": "success"}], "url")
