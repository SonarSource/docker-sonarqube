"""Build and test the images of each supported line with that line's release candidate.

The release candidate of a line is the newest build of its SonarQube branch that passed QA
(master for master, branch-X.Y for release/X.Y). The images are built from the line's own
Dockerfiles, on the runner that tests them, and never pushed.

Usage:
    prerelease.py resolve --lines master,release/2026.5 [--build N] [--tooling-sha SHA] --output bom.json
        (a line without a build is listed in the `unresolved` output; the others are still resolved)
    prerelease.py matrix --bom bom.json --kind docker|helm [--done done.txt]
    prerelease.py build --edition E --version V --zip REPO/PATH.zip --dockerfiles DIR --image NAME:TAG --work DIR
    prerelease.py failures --jobs jobs.jsonl --run-url URL

resolve and build read ARTIFACTORY_URL and ARTIFACTORY_ACCESS_TOKEN from the environment;
resolve also reads GITHUB_TOKEN, when set, to read the lines' commits. Outputs go to
$GITHUB_OUTPUT when it is set.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

GITHUB_API = os.environ.get('GITHUB_API_URL', 'https://api.github.com')
DOCKER_REPOSITORY = 'SonarSource/docker-sonarqube'
CHART_REPOSITORY = 'SonarSource/helm-chart-sonarqube'
ARCHITECTURES = ['amd64', 'arm64']
# Serves the zip to the build: a container on the default bridge network, reached by its IP.
ZIP_SERVER_IMAGE = 'busybox:1.37@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028'

# Build name and Maven path of each edition's zip; the Docker build contexts that use it.
EDITIONS = {
    'developer': {
        'build_name': 'sonar-enterprise-sqs',
        'artifact': 'com/sonarsource/sonarqube/sonarqube-developer',
        'contexts': {'': 'commercial-editions/developer'},
    },
    'enterprise': {
        'build_name': 'sonar-enterprise-sqs',
        'artifact': 'com/sonarsource/sonarqube/sonarqube-enterprise',
        'contexts': {'': 'commercial-editions/enterprise'},
    },
    'datacenter': {
        'build_name': 'sonar-enterprise-sqs',
        'artifact': 'com/sonarsource/sonarqube/sonarqube-datacenter',
        'contexts': {'-app': 'commercial-editions/datacenter/app', '-search': 'commercial-editions/datacenter/search'},
    },
    'community': {
        'build_name': 'sonar-enterprise-sqcb',
        'artifact': 'org/sonarsource/sonarqube/sonar-application',
        'contexts': {'': 'community-build'},
    },
}
# Community Build is only released from master: its builds on other branches are not tested.
MASTER_ONLY_EDITIONS = {'community'}
# The images each chart's kind tests may need: a line without Community Build runs Developer instead.
CHART_EDITIONS = {'sonarqube': ['community', 'developer', 'enterprise'], 'sonarqube-dce': ['datacenter']}

LINE = re.compile(r'^(master|release/(\d{4}\.\d+))$')
BUILD_NUMBER = re.compile(r'^\d+$')
ZIP_URL_CURL = re.compile(r'^.*\bcurl .*\$\{SONARQUBE_ZIP_URL\}.*$', re.MULTILINE)
HTTPS_ONLY = re.compile(r'(?<=\bcurl )--proto "=https" ')


class PrereleaseError(Exception):
    pass


class NoBuildError(PrereleaseError):
    """The line has no build to test; other lines can still be tested."""


def sonar_branch(line):
    match = LINE.match(line)
    if not match:
        raise PrereleaseError(f"'{line}' is not a supported line: master or release/X.Y")
    return 'master' if line == 'master' else f'branch-{match.group(2)}'


def artifactory_url():
    """The Artifactory URL as Vault gives it, like the other workflows that read it."""
    url = os.environ.get('ARTIFACTORY_URL', '').rstrip('/')
    if not url:
        raise PrereleaseError('ARTIFACTORY_URL is not set')
    return url


def artifactory_headers():
    token = os.environ.get('ARTIFACTORY_ACCESS_TOKEN')
    if not token:
        raise PrereleaseError('ARTIFACTORY_ACCESS_TOKEN is not set')
    return {'Authorization': f'Bearer {token}'}


def retryable(error):
    """Network errors, timeouts, 5xx and 429 may pass on a retry; other HTTP errors won't."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500 or error.code == 429
    return True


def failure(error):
    """The HTTP status and Artifactory's own message when it gives one, or the network error."""
    if not isinstance(error, urllib.error.HTTPError):
        return getattr(error, 'reason', error)
    try:
        message = json.loads(error.read())['errors'][0]['message']
    except (AttributeError, HTTPException, LookupError, OSError, TypeError, ValueError):
        message = ''
    return f'HTTP {error.code}: {message}' if message else f'HTTP {error.code}'


def annotation(message):
    """A GitHub error annotation, with %, CR and LF escaped so a multi-line message shows whole."""
    return '::error::' + str(message).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def http(url, data=None, headers=None, retries=3):
    """The response body of a GET (or a POST when data is given), retried on errors that may pass."""
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except (OSError, HTTPException) as error:
            if not retryable(error) or attempt == retries:
                raise PrereleaseError(f'{request.get_method()} {url}: {failure(error)}') from None
        time.sleep(5 * attempt)
    raise AssertionError('unreachable')


# Builds compared per edition: Community Build is a separate build, promoted on its own, so its
# newest build that passed QA can differ from the commercial editions' newest.
CANDIDATES = 20


def aql_query(edition, branch, build=None):
    """The newest zips of an edition on a branch: those that passed QA, or the given build's."""
    spec = EDITIONS[edition]
    name = spec['artifact'].rsplit('/', 1)[1]
    criteria = {
        'artifact.module.build.name': spec['build_name'],
        'artifact.module.build.@buildInfo.env.GITHUB_REF_NAME': branch,
        # The exact folder: sonarqube-enterprise-*.zip alone would also match sonarqube-enterprise-lw.
        'path': {'$match': f"{spec['artifact']}/*"},
        'name': {'$match': f'{name}-*.{build}.zip' if build else f'{name}-*.zip'},
    }
    if not build:
        criteria['artifact.module.build.promotion.status'] = 'it-passed'
    return (f'items.find({json.dumps(criteria)})'
            f'.include("repo","path","name","created").sort({{"$desc":["created"]}}).limit({1 if build else CANDIDATES})')


def find_zips(edition, branch, build=None, post=None):
    body = (post or http)(f'{artifactory_url()}/api/search/aql', data=aql_query(edition, branch, build).encode(),
                headers={'Content-Type': 'text/plain', **artifactory_headers()})
    return [{'version': item['path'].rsplit('/', 1)[1], 'path': f"{item['repo']}/{item['path']}/{item['name']}"}
            for item in json.loads(body).get('results') or []]


def build_number(found):
    return found['version'].rsplit('.', 1)[1]


def pick_builds(branch, editions, build=None, post=None):
    """Each edition's zip of the newest build that every edition has: that passed QA, or the given one."""
    by_number = {}
    for edition in editions:
        found = find_zips(edition, branch, build, post)
        if not found:
            raise NoBuildError(f'no {edition} zip on {branch}' + (f' for build {build}' if build else ' that passed QA'))
        # Oldest first, so the newest upload of a build number wins.
        by_number[edition] = {build_number(zip_): zip_ for zip_ in reversed(found)}
    shared = set.intersection(*(set(numbers) for numbers in by_number.values()))
    if not shared:
        newest = ', '.join(f'{edition} {max(numbers, key=int)}' for edition, numbers in by_number.items())
        raise NoBuildError(f'{branch}: no build that passed QA has every edition (newest: {newest})')
    number = max(shared, key=int)
    return {edition: numbers[number] for edition, numbers in by_number.items()}


def commit_sha(repository, ref, get=None):
    headers = {'Accept': 'application/vnd.github+json'}
    if os.environ.get('GITHUB_TOKEN'):
        headers['Authorization'] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    return json.loads((get or http)(f'{GITHUB_API}/repos/{repository}/commits/{ref}', headers=headers))['sha']


def resolve(lines, build=None, tooling_sha=None, post=None, get=None):
    """The bill of materials: for each line, its zips and the commits of its Dockerfiles and chart.

    A line without a build goes to `unresolved` with the reason, and the other lines are still tested;
    any other error (settings, access, an unreachable server) stops the run.
    """
    if build and len(lines) != 1:
        raise PrereleaseError('--build applies to one line only')
    if build and not BUILD_NUMBER.match(build):
        raise PrereleaseError(f"'{build}' is not a build number like 137309")
    branches = {line: sonar_branch(line) for line in lines}
    bom = {'schema': 1, 'tooling_sha': tooling_sha, 'lines': [], 'unresolved': []}
    for line, branch in branches.items():
        try:
            editions = [e for e in EDITIONS if e not in MASTER_ONLY_EDITIONS or branch == 'master']
            builds = pick_builds(branch, editions, build, post)
            bom['lines'].append({
                'line': line,
                'sonar_branch': branch,
                'docker_sha': commit_sha(DOCKER_REPOSITORY, line, get),
                'chart_sha': commit_sha(CHART_REPOSITORY, line, get),
                'builds': builds,
            })
        except NoBuildError as error:
            bom['unresolved'].append({'line': line, 'error': str(error)})
    return bom


def slug(text):
    return re.sub(r'[^A-Za-z0-9.]+', '-', text)


def matrix(bom, kind, done=()):
    """The jobs still to run: one per line, edition and architecture (docker) or line and chart (helm).

    A job is skipped when its key passed already: same build, Dockerfiles, chart and tooling commits.
    """
    done = set(done)
    tooling = (bom.get('tooling_sha') or 'none')[:12]
    include = []
    for entry in bom['lines']:
        builds = entry['builds']
        if kind == 'docker':
            for edition, found in builds.items():
                for arch in ARCHITECTURES:
                    include.append({
                        'line': entry['line'], 'edition': edition, 'arch': arch,
                        'test': 'docker-compose' if edition == 'datacenter' else 'docker',
                        'version': found['version'], 'zip': found['path'], 'docker_sha': entry['docker_sha'],
                        'key': f"prerelease-docker-{slug(entry['line'])}-{edition}-{arch}-{found['version']}-{entry['docker_sha'][:12]}-{tooling}",
                    })
        elif kind == 'helm':
            for chart, editions in CHART_EDITIONS.items():
                needed = {e: builds[e] for e in editions if e in builds}
                versions = '-'.join(f"{e}{b['version']}" for e, b in needed.items())
                include.append({
                    'line': entry['line'], 'chart': chart, 'builds': needed,
                    'docker_sha': entry['docker_sha'], 'chart_sha': entry['chart_sha'],
                    'key': f"prerelease-helm-{slug(entry['line'])}-{chart}-{versions}-{entry['docker_sha'][:12]}-{entry['chart_sha'][:12]}-{tooling}",
                })
        else:
            raise PrereleaseError(f"unknown kind '{kind}'")
    todo = [job for job in include if job['key'] not in done]
    return {'include': todo}, len(include) - len(todo)


def patch_dockerfile(text):
    """Let the Dockerfile download the zip over plain HTTP, from the local server.

    Only the curl calls that fetch ${SONARQUBE_ZIP_URL} (the zip and its .asc) lose
    `--proto "=https"`; a call without it (release/2025.4) already allows HTTP and is kept.
    Fails unless both calls are there, so a reworded Dockerfile can't skip the zip.
    """
    count = len(ZIP_URL_CURL.findall(text))
    patched = ZIP_URL_CURL.sub(lambda match: HTTPS_ONLY.sub('', match.group(0)), text)
    left = [line for line in patched.splitlines() if 'SONARQUBE_ZIP_URL}' in line and '--proto' in line]
    if count < 2 or left:
        raise PrereleaseError(f'the Dockerfile no longer downloads the zip and its .asc as expected ({count} curl calls found)')
    return patched


def download(url, target, headers, retries=3):
    """Streams url to target, retried on errors that may pass; keeps an existing file of the same size."""
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as response:
                size = int(response.headers.get('Content-Length', -1))
                if target.exists() and target.stat().st_size == size:
                    return target
                partial = target.with_name(target.name + '.part')
                with open(partial, 'wb') as out:
                    shutil.copyfileobj(response, out, length=8 * 1024 * 1024)
                if size >= 0 and partial.stat().st_size != size:
                    raise PrereleaseError(f'{url}: got {partial.stat().st_size} of {size} bytes')
                partial.replace(target)
                return target
        except (OSError, HTTPException, PrereleaseError) as error:
            if not retryable(error) or attempt == retries:
                detail = failure(error) if isinstance(error, urllib.error.HTTPError) else error
                raise PrereleaseError(f'GET {url}: {detail}') from None
            time.sleep(10 * attempt)
    raise AssertionError('unreachable')


def run(command, **kwargs):
    print('+ ' + ' '.join(command), flush=True)
    return subprocess.run(command, check=True, text=True, **kwargs)


def build(edition, version, zip_path, dockerfiles, image, work):
    """Builds the edition's images from the line's Dockerfiles; returns the image names."""
    contexts = EDITIONS[edition]['contexts']
    work.mkdir(parents=True, exist_ok=True)
    zip_name = zip_path.rsplit('/', 1)[1]
    headers = artifactory_headers()
    for suffix in ('', '.asc'):
        download(f'{artifactory_url()}/{zip_path}{suffix}', work / f'{zip_name}{suffix}', headers)

    server = run(['docker', 'run', '--detach', '--rm', '--volume', f'{work.resolve()}:/srv:ro',
                  ZIP_SERVER_IMAGE, 'httpd', '-f', '-p', '8000', '-h', '/srv'], capture_output=True).stdout.strip()
    images = []
    try:
        # The per-network address: Docker 29 no longer returns the top-level NetworkSettings.IPAddress.
        ip = run(['docker', 'inspect', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', server],
                 capture_output=True).stdout.strip()
        if not ip:
            raise PrereleaseError(f'could not read the IP address of the zip server {server}')
        for suffix, context in contexts.items():
            source = dockerfiles / context
            if not (source / 'Dockerfile').is_file():
                raise PrereleaseError(f'{source}/Dockerfile not found')
            copy = work / f'context{suffix or "-main"}'
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(source, copy)
            dockerfile = copy / 'Dockerfile'
            dockerfile.write_text(patch_dockerfile(dockerfile.read_text()))
            name = f'{image}{suffix}'
            run(['docker', 'build', '--pull', '--tag', name,
                 '--build-arg', f'SONARQUBE_VERSION={version}',
                 '--build-arg', f'SONARQUBE_ZIP_URL=http://{ip}:8000/{zip_name}',
                 str(copy)])
            images.append(name)
    finally:
        subprocess.run(['docker', 'rm', '--force', server], capture_output=True)
    return images


def failure_message(jobs, run_url):
    """The Slack message for a run: the failed jobs, whose names carry the line, edition and build."""
    failed = [job['name'] for job in jobs if job.get('conclusion') == 'failure']
    lines = '\n'.join(f'• {name}' for name in failed) or '• (no job failed: a setup step did)'
    return f'Pre-release tests failed:\n{lines}\n{run_url}'


def write_outputs(values):
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    with open(path, 'a') as out:
        for key, value in values.items():
            out.write(f'{key}={value}\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('resolve')
    p.add_argument('--lines', required=True, help='comma-separated: master,release/2026.5')
    p.add_argument('--build', default='', help='a build number instead of the newest that passed QA')
    p.add_argument('--tooling-sha', default=os.environ.get('GITHUB_SHA'))
    p.add_argument('--output', type=Path, required=True)
    p = commands.add_parser('matrix')
    p.add_argument('--bom', type=Path, required=True)
    p.add_argument('--kind', choices=['docker', 'helm'], required=True)
    p.add_argument('--done', type=Path, help='keys of the jobs that already passed, one per line')
    p = commands.add_parser('build')
    p.add_argument('--edition', choices=sorted(EDITIONS), required=True)
    p.add_argument('--version', required=True)
    p.add_argument('--zip', required=True, help='repository/path/name.zip in Artifactory')
    p.add_argument('--dockerfiles', type=Path, required=True, help="a checkout of the line's Dockerfiles")
    p.add_argument('--image', required=True, help='name:tag; Data Center gets -app and -search appended')
    p.add_argument('--work', type=Path, required=True)
    p = commands.add_parser('failures')
    p.add_argument('--jobs', type=Path, required=True, help='the run\'s jobs, one JSON object per line')
    p.add_argument('--run-url', required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == 'resolve':
            lines = [line.strip() for line in args.lines.split(',') if line.strip()]
            bom = resolve(lines, args.build or None, args.tooling_sha)
            args.output.write_text(json.dumps(bom, indent=2) + '\n')
            for entry in bom['lines']:
                print(f"{entry['line']}: " + ', '.join(f"{e} {b['version']}" for e, b in entry['builds'].items()))
            for entry in bom['unresolved']:
                print(annotation(f"{entry['line']}: {entry['error']}"))
            write_outputs({'bom': json.dumps(bom, separators=(',', ':')),
                           'unresolved': ','.join(entry['line'] for entry in bom['unresolved'])})
        elif args.command == 'matrix':
            done = args.done.read_text().split() if args.done and args.done.exists() else []
            jobs, skipped = matrix(json.loads(args.bom.read_text()), args.kind, done)
            print(f"{len(jobs['include'])} {args.kind} jobs to run, {skipped} already passed")
            write_outputs({'matrix': json.dumps(jobs, separators=(',', ':')), 'count': len(jobs['include'])})
        elif args.command == 'failures':
            jobs = [json.loads(line) for line in args.jobs.read_text().splitlines() if line.strip()]
            message = failure_message(jobs, args.run_url)
            print(message)
            write_outputs({'message': json.dumps(message)})
        else:
            images = build(args.edition, args.version, args.zip, args.dockerfiles, args.image, args.work)
            write_outputs({'images': ' '.join(images)})
    except PrereleaseError as error:
        print(annotation(error))
        return 1
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or '').strip()
        if detail:
            print(detail)
        message = f"{' '.join(error.cmd)} exited with {error.returncode}" + (f': {detail}' if detail else '')
        print(annotation(message))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
