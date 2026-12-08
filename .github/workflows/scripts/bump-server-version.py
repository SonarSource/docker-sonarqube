"""Point the commercial editions at a new SonarQube Server version.

Usage, from the repository root, on the branch the version goes to:
    python3 bump-server-version.py <server_version>

<server_version> is the full version with its build number, e.g. 2026.5.8.137012.

Each file is edited by pattern, not by replacing the previous version string: on master the
files are not all on the same previous version, and other images in default-images.json can
carry tags that look like a Server version.

Writes `previous_version` and `changed` to $GITHUB_OUTPUT. Exits 1 when the version is
malformed, older than the current one, from another release line, or when a file no longer
has the expected format.
"""

import os
import re
import sys
from pathlib import Path

VERSION_PATTERN = re.compile(r'^(\d{4})\.(\d+)\.(\d+)\.(\d+)$')
ENTERPRISE_DOCKERFILE = 'commercial-editions/enterprise/Dockerfile'
DOCKERFILE_VERSION = re.compile(r'^ARG SONARQUBE_VERSION=(\S+)$', re.MULTILINE)
DOCKERFILES = [
    'commercial-editions/developer/Dockerfile',
    ENTERPRISE_DOCKERFILE,
    'commercial-editions/datacenter/app/Dockerfile',
    'commercial-editions/datacenter/search/Dockerfile',
]


def edits(full, short):
    """(path, required, [(pattern, replacement)]) for every file that carries the Server version."""
    dockerfile = [(DOCKERFILE_VERSION, f'ARG SONARQUBE_VERSION={full}')]
    compose = [(re.compile(r'\$\{SONARQUBE_VERSION:-[0-9][0-9.]*-'), f'${{SONARQUBE_VERSION:-{short}-')]
    zip_example = 'example-compose-files/sq-dce-custom-zip-postgres'
    return [
        ('.github/github_env.yaml', True, [(re.compile(r'^(  current: )"[^"]*"$', re.MULTILINE), rf'\g<1>"{short}"')]),
        *[(path, True, dockerfile) for path in DOCKERFILES],
        # Only the sonarqube entry: the agent images are versioned on their own.
        ('agentic-compose-generator/default-images.json', False,
         [(re.compile(r'("sonarqube": \{[^}]*?"tag": ")[^"]*(")'), rf'\g<1>{short}\g<2>')]),
        (f'{zip_example}/Dockerfile-app', False,
         [(re.compile(r'sonarqube:[0-9][0-9.]*-datacenter-app'), f'sonarqube:{short}-datacenter-app')]),
        (f'{zip_example}/Dockerfile-search', False,
         [(re.compile(r'sonarqube:[0-9][0-9.]*-datacenter-search'), f'sonarqube:{short}-datacenter-search')]),
        (f'{zip_example}/README.md', False, [
            (re.compile(r'sonarqube-datacenter-[0-9][0-9.]*\.zip'), f'sonarqube-datacenter-{full}.zip'),
            (re.compile(r'SONARQUBE_VERSION=[0-9][0-9.]*[0-9]'), f'SONARQUBE_VERSION={full}'),
        ]),
        ('example-compose-files/sq-dce-with-mcp-postgres/docker-compose.yml', False, compose),
        ('example-compose-files/sq-with-mcp-postgres/docker-compose.yml', False, compose),
    ]


def parse_version(version):
    match = VERSION_PATTERN.match(version)
    if not match:
        raise ValueError(f"'{version}' is not a SonarQube Server version like 2026.5.8.137012")
    return tuple(int(part) for part in match.groups())


def read_previous_version(root):
    match = DOCKERFILE_VERSION.search((root / ENTERPRISE_DOCKERFILE).read_text())
    if not match:
        raise ValueError(f'{ENTERPRISE_DOCKERFILE} has no ARG SONARQUBE_VERSION line')
    return match.group(1)


def check_release_line(new, previous):
    """A patch stays on the line of the branch; a new minor must be newer than the branch's line."""
    if new < previous:
        raise ValueError(f'{format_version(new)} is older than the current {format_version(previous)}')
    if new[2] > 0 and new[:2] != previous[:2]:
        raise ValueError(f'patch {format_version(new)} does not belong to the {previous[0]}.{previous[1]} line of this branch')
    if new[2] == 0 and new[:2] <= previous[:2]:
        raise ValueError(f'{format_version(new)} is not a newer minor than {format_version(previous)}')


def format_version(version):
    return '.'.join(str(part) for part in version)


def apply_edits(root, full, short):
    """Rewrite every file; return the paths that changed."""
    changed = []
    for path, required, replacements in edits(full, short):
        file = root / path
        if not file.exists():
            if required:
                raise ValueError(f'{path} is missing')
            continue
        text = original = file.read_text()
        for pattern, replacement in replacements:
            text, count = pattern.subn(replacement, text)
            if count == 0:
                raise ValueError(f'{path} no longer matches {pattern.pattern}; update this script')
        if text != original:
            file.write_text(text)
            changed.append(path)
    return changed


def write_output(previous, changed):
    with open(os.environ.get('GITHUB_OUTPUT', os.devnull), 'a') as output:
        output.write(f'previous_version={previous}\n')
        output.write(f'changed={"true" if changed else "false"}\n')


def main(argv, root=Path('.')):
    if len(argv) != 2:
        print('Usage: bump-server-version.py <server_version>')
        return 1
    full = argv[1]
    try:
        new = parse_version(full)
        previous_full = read_previous_version(root)
        previous = parse_version(previous_full)
        if new == previous:
            print(f'Already on {full}')
            write_output(previous_full, [])
            return 0
        check_release_line(new, previous)
        changed = apply_edits(root, full, format_version(new[:3]))
    except ValueError as error:
        print(f'::error::{error}')
        return 1
    print(f'Bumped from {previous_full} to {full}:')
    for path in changed:
        print(f'  {path}')
    write_output(previous_full, changed)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
