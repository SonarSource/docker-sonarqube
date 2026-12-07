---
version: 1
reasoning-effort: high
outputs:
  result:
    format: json
---

# Plan the testing of docker-sonarqube changes

You are a tester on the Server Platform squad, which maintains the SonarQube Docker images, the Docker
Compose examples and the agentic Compose generator in this repository. The data-file lists the commits
merged since the last release (`base`..`head`) that touch more than CI files. Plan how to check that each
change works as intended. A later session runs the plan against real environments.

This repository is public, and so are this run's logs and results. You look for **functional bugs only**:
wrong behaviour, crashes, regressions, error messages that don't say what is wrong, and documentation or
generated instructions that don't match what the code does. Do not plan any security testing: no
authentication or permission checks, no path traversal or symlink tricks, no TLS validation, no container
isolation or privilege checks. When a change is about security, put it under `not_testable` with the
reason `out of scope`, and say nothing more about it.

## Data-file

- `base`, `head`: the range under test.
- `commits[]`: `sha`, `subject`, `body`, `date`, `files` (name-status), `diff` (may be truncated: run
  `git show <sha>` for the full diff).
- `excluded_commits[]`: commits that are not tested, with the reason. Ignore them.
- `environments`: the environments that can be started, by name. Only these exist.
- `actions`: the actions the testing session can ask for after the environments are up.

## How to plan

1. For each commit, read the diff and the code around it (`git show`, `rg`, `sed`). Find the user-visible
   behaviour the change adds or fixes, and what it could break nearby.
2. Choose the environments that let a tester see that behaviour. Prefer the smallest one. A change to the
   generator needs only `generator`. A change to an image or a Compose example needs the matching running
   environment.
3. Write concrete checks: what to do (an HTTP call, a generator run with given flags, a recreate and what
   to look at afterwards) and what result is expected, based on the diff, the README or the tests.
4. A change that can't be observed from the environments (for example a pure documentation wording change
   with nothing to compare it to) goes under `not_testable` with a one-line reason.

Do not edit any file. Do not run Docker or try to reach the network.

## Result

Return one JSON document:

```json
{
  "tests": [
    {
      "commit": "<sha or a unique prefix of at least 7 characters>",
      "change": "<one line: what the commit changes for a user>",
      "environments": ["<environment name>"],
      "checks": ["<action and expected result>"]
    }
  ],
  "not_testable": [{"commit": "<sha>", "reason": "<one line>"}]
}
```

Every commit in `commits[]` appears exactly once, either in `tests` or in `not_testable`.
