"""Unit tests for generate.py: input validation, the output scans and regeneration.

Stdlib only, like the generator. Run from agentic-compose-generator/ with:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "generate.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["generate"] = module
    spec.loader.exec_module(module)
    return module


gen = _load_module()


def run(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = gen.main(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def env_value(bundle: Path, key: str) -> str:
    for line in (bundle / ".env").read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    raise AssertionError(f"{key} not in .env")


class InputsSchemaTest(unittest.TestCase):
    def test_schema_is_json_and_requires_edition(self):
        code, out, _ = run("--print-inputs-schema")
        self.assertEqual(code, 0)
        schema = json.loads(out)
        self.assertEqual(schema["required"], ["edition"])
        self.assertIn("storage", schema["properties"])
        self.assertEqual(schema["properties"]["edition"]["enum"], ["enterprise", "datacenter", "none"])

    def test_every_profile_matches_the_schema_keys(self):
        properties = set(json.loads(run("--print-inputs-schema")[1])["properties"])
        for profile in sorted((SCRIPT_PATH.parent / "profiles").glob("*.json")):
            with self.subTest(profile=profile.name):
                self.assertLessEqual(set(json.loads(profile.read_text())), properties)


class ProfilesTest(unittest.TestCase):
    # tests/lint.sh also validates these bundles with `docker compose config`; this runs without Docker.
    def test_every_profile_generates(self):
        for profile in sorted((SCRIPT_PATH.parent / "profiles").glob("*.json")):
            with self.subTest(profile=profile.name), tempfile.TemporaryDirectory() as tmp:
                bundle = Path(tmp) / "bundle"
                code, _, err = run("--profile", str(profile), "--out", str(bundle))
                self.assertEqual(code, 0, err)
                self.assertTrue((bundle / "docker-compose.yaml").is_file())
                self.assertTrue((bundle / gen.MANIFEST_FILE).is_file())


class RefusalsTest(unittest.TestCase):
    def assert_refused(self, *argv: str, message: str):
        code, out, err = run(*argv, "--out", "-")
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertIn(message, err)

    def test_nfs_without_server(self):
        self.assert_refused("--edition", "enterprise", "--storage", "nfs", message="--nfs-server")

    def test_developer_edition_is_refused(self):
        self.assert_refused("--edition", "developer", message="not supported")
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "p.json"
            profile.write_text(json.dumps({"edition": "developer"}))
            self.assert_refused("--profile", str(profile), message="not supported")

    def test_windows_storage_path_points_to_object_storage(self):
        for path in ("C:\\agentic", "D:/agentic", "\\\\fileserver\\agentic"):
            for storage in ("hostpath", "nfs"):
                with self.subTest(path=path, storage=storage):
                    extra = ("--nfs-server", "nfs.internal", "--nfs-export", "/export") if storage == "nfs" else ()
                    self.assert_refused("--edition", "none", "--storage", storage, "--storage-path", path,
                                        "--db-host", "db.internal", "--db-password", "x", *extra,
                                        message="Use --storage s3")

    def test_windows_hostpath_on_a_bundled_edition_points_to_local_or_s3(self):
        self.assert_refused("--edition", "enterprise", "--storage", "hostpath", "--storage-path", "C:\\agentic",
                            message="Use --storage local")

    def test_double_slash_linux_path_is_not_a_windows_path(self):
        self.assertFalse(gen.is_windows_path("//mnt/agentic"))
        self.assertTrue(gen.is_windows_path("C:\\agentic"))

    def test_edition_none_with_local_storage(self):
        self.assert_refused("--edition", "none", "--storage", "local", message="--storage")

    def test_external_db_without_host(self):
        self.assert_refused("--edition", "enterprise", "--db", "external", "--db-password", "x",
                            message="--db-host")

    def test_unknown_profile_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "p.json"
            profile.write_text(json.dumps({"edition": "enterprise", "storgae": "local"}))
            self.assert_refused("--profile", str(profile), message="storgae")


class ScanForbiddenTest(unittest.TestCase):
    def test_leftover_placeholder(self):
        problems = gen.scan_forbidden({"README.md": "see ${UNRESOLVED}\n", ".env": ""})
        self.assertEqual(problems, ["leftover unresolved placeholder ${UNRESOLVED} in README.md"])

    def test_compose_defaults_are_not_placeholders(self):
        self.assertEqual(gen.scan_forbidden({"docker-compose.yaml": "port: ${PORT:-9000}\n", ".env": "A=b\n"}), [])

    def test_forbidden_strings(self):
        saved = gen.FORBIDDEN_STRINGS
        gen.FORBIDDEN_STRINGS = ("do-not-ship",)
        try:
            self.assertEqual(gen.scan_forbidden({"docker-compose.yaml": "x: fine\n", ".env": "X=do-not-ship\n"}),
                             ["forbidden string leaked into output: 'do-not-ship' in .env"])
            self.assertEqual(gen.scan_forbidden({"docker-compose.yaml": "x: fine\n"}), [])
        finally:
            gen.FORBIDDEN_STRINGS = saved

    def test_docs_are_scanned(self):
        # The heading of the bundle README, which appears nowhere in the compose file or .env.
        saved = gen.FORBIDDEN_STRINGS
        gen.FORBIDDEN_STRINGS = ("agentic pack — generated bundle",)
        try:
            code, out, err = run("--edition", "enterprise", "--out", "-")
        finally:
            gen.FORBIDDEN_STRINGS = saved
        self.assertEqual(code, 1, err)
        self.assertIn("forbidden string leaked into output: 'agentic pack — generated bundle' in README.md", err)


class LoadConfigTest(unittest.TestCase):
    def test_abbreviated_flags_are_refused(self):
        # An abbreviation would escape the CLI-over-profile check, so argparse must reject it.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            gen.load_config(["--edition", "enterprise", "--db-pass", "x"])


class S3EgressTest(unittest.TestCase):
    def resolve(self, *argv: str):
        args, _parser = gen.load_config(["--edition", "enterprise", "--storage", "s3",
                                         "--s3-bucket", "jobs", "--s3-region", "eu-west-1", *argv])
        notes = gen.validate_and_normalize(args)
        return args, notes

    def test_aws_defaults_to_virtual_hosted_bucket_host(self):
        args, notes = self.resolve()
        self.assertEqual(args.s3_path_style, "false")
        self.assertEqual(args.s3_allowed_domain, "jobs.s3.eu-west-1.amazonaws.com")
        self.assertEqual(args.s3_allowed_port, "443")
        self.assertFalse([n for n in notes if "s3-path-style" in n])

    def test_aws_path_style_allowlists_the_regional_host(self):
        args, notes = self.resolve("--s3-path-style", "true")
        self.assertEqual(args.s3_allowed_domain, "s3.eu-west-1.amazonaws.com")
        self.assertTrue([n for n in notes if "every bucket in the region" in n])

    def test_endpoint_defaults_to_path_style(self):
        args, _notes = self.resolve("--s3-endpoint", "http://minio:9000")
        self.assertEqual(args.s3_path_style, "true")
        self.assertEqual(args.s3_allowed_domain, "minio")
        self.assertEqual(args.s3_allowed_port, "9000")

    def test_endpoint_keeps_an_explicit_style(self):
        args, _notes = self.resolve("--s3-endpoint", "https://s3.example.com", "--s3-path-style", "false")
        self.assertEqual(args.s3_path_style, "false")
        self.assertEqual(args.s3_allowed_domain, "jobs.s3.example.com")
        self.assertEqual(args.s3_allowed_port, "443")

    def test_dotted_aws_bucket_defaults_to_path_style(self):
        args, notes = self.resolve("--s3-bucket", "acme.jobs")
        self.assertEqual(args.s3_path_style, "true")
        self.assertEqual(args.s3_allowed_domain, "s3.eu-west-1.amazonaws.com")
        self.assertTrue([n for n in notes if "bucket name has dots" in n])


class HunterImdsTest(unittest.TestCase):
    def proxy_env(self, *argv: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--edition", "none", "--db", "external", "--db-host", "db", "--db-password", "x",
                               "--storage", "s3", "--s3-bucket", "jobs", "--s3-region", "eu-west-1",
                               "--tls", "off", *argv, "--out", str(bundle))
            self.assertEqual(code, 0, err)
            compose = (bundle / "docker-compose.yaml").read_text()
        return next(line.strip() for line in compose.splitlines() if "AGENTIC_HUNTER_IMDS_ALLOWED" in line)

    def test_metadata_service_is_blocked_by_default(self):
        self.assertEqual(self.proxy_env("--components", "hunter"), 'AGENTIC_HUNTER_IMDS_ALLOWED: "false"')

    def test_hunter_imds_on_reaches_the_proxy(self):
        self.assertEqual(self.proxy_env("--components", "hunter", "--hunter-imds", "on"),
                         'AGENTIC_HUNTER_IMDS_ALLOWED: "true"')

    def test_hunter_imds_is_ignored_without_hunter(self):
        self.assertEqual(self.proxy_env("--components", "remediation", "--hunter-imds", "on"),
                         'AGENTIC_HUNTER_IMDS_ALLOWED: "false"')


class ImageRefTest(unittest.TestCase):
    def args(self, *argv: str):
        args, _ = gen.load_config(["--edition", "enterprise", *argv])
        gen.validate_and_normalize(args)
        return args

    def test_defaults_are_public_docker_hub_images(self):
        args = self.args()
        for component in gen.AGENTIC_IMAGES:
            self.assertTrue(gen.image_ref(args, component).startswith("sonarsource/"), component)

    def test_image_tag_overrides_agentic_images_only(self):
        args = self.args("--image-tag", "9.9.9")
        self.assertTrue(gen.image_ref(args, "agent-orchestrator").endswith(":9.9.9"))
        self.assertNotIn("9.9.9", gen.image_ref(args, "postgres"))

    def test_third_party_images_are_pinned_by_digest(self):
        for component, image in gen.DEFAULT_IMAGES.items():
            if component in gen.AGENTIC_IMAGES or component == "sonarqube":
                continue
            with self.subTest(component=component):
                self.assertTrue(image.get("digest", "").startswith("sha256:"))


class CustomCaDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bundle = Path(self._tmp.name) / "bundle"

    def tearDown(self):
        self._tmp.cleanup()

    def generate(self, ca_dir: str) -> tuple[int, str]:
        code, _, err = run("--edition", "enterprise", "--tls", "off", "--custom-ca-dir", ca_dir,
                           "--out", str(self.bundle))
        return code, err

    def test_bare_name_is_written_as_a_path(self):
        code, err = self.generate("certs")
        self.assertEqual(code, 0, err)
        self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), "./certs")
        self.assertIn("named volume", err)
        self.assertTrue((self.bundle / "certs").is_dir())

    def test_nested_bare_name_is_written_as_a_path(self):
        self.assertEqual(self.generate("a/b")[0], 0)
        self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), "./a/b")

    def test_path_forms_are_kept(self):
        for value in ("./certs", ".certs", "/opt/certs"):
            with self.subTest(value=value):
                code, err = self.generate(value)
                self.assertEqual(code, 0, err)
                self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), value)
                self.assertNotIn("named volume", err)

    def test_empty_directory_is_warned_about_by_name(self):
        code, err = self.generate("./certs")
        self.assertEqual(code, 0, err)
        self.assertIn("warning: --custom-ca-dir './certs' holds no CA file", err)
        self.assertNotIn("does not exist", err)

    def test_missing_absolute_directory_is_warned_about_by_name(self):
        missing = (Path(self._tmp.name) / "missing").as_posix()  # the generator refuses backslashes
        code, err = self.generate(missing)
        self.assertEqual(code, 0, err)
        self.assertIn(f"warning: --custom-ca-dir '{missing}' does not exist", err)
        self.assertNotIn("holds no CA file", err)

    def test_other_users_home_directory_is_refused(self):
        for value in ("~certs", "~nosuchuser/ca"):
            with self.subTest(value=value):
                code, _, err = run("--edition", "enterprise", "--custom-ca-dir", value, "--out", "-")
                self.assertEqual(code, 1, err)
                self.assertIn("must be '~' or '~/name'", err)
                self.assertNotIn("Traceback", err)

    def test_home_directory_path_is_resolved_on_the_host(self):
        home = Path(self._tmp.name) / "home"
        (home / "certs").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            code, err = self.generate("~/certs")
            self.assertEqual(code, 0, err)
            self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), "~/certs")
            self.assertIn("holds no CA file", err)
            self.assertFalse((self.bundle / "~").exists(), "created a literal ~ directory in the bundle")
            (home / "certs" / "my-ca.pem").write_text("x")
            code, err = self.generate("~/certs")
            self.assertEqual(code, 0, err)
            self.assertNotIn("warning", err)

    def test_directory_with_a_ca_file_is_not_warned_about(self):
        for name in ("my-ca.crt", "my-ca.pem"):
            with self.subTest(name=name):
                ca_dir = Path(self._tmp.name) / "abs"
                ca_dir.mkdir(exist_ok=True)
                (ca_dir / name).write_text("x")
                code, err = self.generate(ca_dir.as_posix())
                self.assertEqual(code, 0, err)
                self.assertNotIn("holds no CA file", err)
                (ca_dir / name).unlink()

    def test_bundle_ca_directory_is_not_warned_about(self):
        code, _, err = run("--edition", "none", "--tls", "on", "--storage", "s3", "--db-host", "db",
                           "--db-password", "p", "--out", str(self.bundle))
        self.assertEqual(code, 0, err)
        self.assertNotIn("holds no CA file", err)

    def test_null_in_a_profile_means_no_custom_ca_dir(self):
        profile = Path(self._tmp.name) / "profile.json"
        profile.write_text(json.dumps({"edition": "enterprise", "tls": "off", "custom_ca_dir": None}))
        code, _, err = run("--profile", str(profile), "--out", str(self.bundle))
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("CUSTOM_CA_DIR", (self.bundle / ".env").read_text())

    def test_plain_value_error_wins_over_the_home_directory_error(self):
        code, _, err = run("--edition", "enterprise", "--custom-ca-dir", "~$HOME/ca", "--out", "-")
        self.assertEqual(code, 1, err)
        self.assertIn("must not contain whitespace, quotes, '$'", err)

    def test_drive_letter_path_is_external_on_every_host(self):
        code, _, err = run("--edition", "none", "--tls", "on", "--storage", "s3", "--db-host", "db",
                           "--db-password", "p", "--custom-ca-dir", "C:/certs", "--out", str(self.bundle))
        self.assertEqual(code, 0, err)
        self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), "C:/certs")
        self.assertIn("copy tls/ca.crt into C:/certs", err)
        self.assertNotIn("--custom-ca-dir 'C:/certs' would be read", err)
        if os.name != "nt":
            self.assertFalse((self.bundle / "C:").exists(), "created a literal C: directory in the bundle")
            self.assertNotIn("does not exist", err)

    def test_path_that_is_a_file_is_not_called_missing(self):
        not_a_dir = Path(self._tmp.name) / "ca.pem"
        not_a_dir.write_text("x")
        code, err = self.generate(not_a_dir.as_posix())
        self.assertEqual(code, 0, err)
        self.assertIn("is not a directory on this machine", err)
        self.assertNotIn("does not exist", err)

    def test_only_regular_files_with_the_exact_suffix_count(self):
        ca_dir = Path(self._tmp.name) / "abs"
        (ca_dir / "old.crt").mkdir(parents=True)
        (ca_dir / "UPPER.PEM").write_text("x")  # truststore-init's glob is case-sensitive
        (ca_dir / ".hidden.crt").write_text("x")  # and a shell '*' never matches a leading dot
        if os.name != "nt":
            (ca_dir / "dangling.pem").symlink_to(Path(self._tmp.name) / "nowhere")
        code, err = self.generate(ca_dir.as_posix())
        self.assertEqual(code, 0, err)
        self.assertIn("holds no CA file", err)

    def test_unreadable_directory_does_not_fail_the_run(self):
        ca_dir = Path(self._tmp.name) / "abs"
        ca_dir.mkdir()
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            code, err = self.generate(ca_dir.as_posix())
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertIn("wrote bundle", err)

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_symlink_out_of_the_bundle_is_refused_before_the_bundle_ca_is_written(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        self.bundle.mkdir()
        (self.bundle / "link").symlink_to(outside)
        code, _, err = run("--edition", "none", "--tls", "on", "--storage", "s3", "--db-host", "db",
                           "--db-password", "p", "--custom-ca-dir", "./link/ca", "--out", str(self.bundle))
        self.assertEqual(code, 1, err)
        self.assertIn("must stay inside the bundle directory", err)
        self.assertFalse((outside / "ca").exists())
        self.assertFalse((self.bundle / "docker-compose.yaml").exists())

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_tls_directory_symlinked_out_of_the_bundle_is_refused_before_certs_are_written(self):
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        self.bundle.mkdir()
        (self.bundle / "tls").symlink_to(outside)
        code, _, err = run("--edition", "none", "--tls", "on", "--storage", "s3", "--db-host", "db",
                           "--db-password", "p", "--out", str(self.bundle))
        self.assertEqual(code, 1, err)
        self.assertIn("'tls/ca.crt' resolves outside the bundle directory", err)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.bundle / "docker-compose.yaml").exists())

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_symlinked_directory_is_kept_when_nothing_is_written_into_it(self):
        outside = Path(self._tmp.name) / "my-ca"
        outside.mkdir()
        (outside / "ca.crt").write_text("x")
        self.bundle.mkdir()
        (self.bundle / "certs").symlink_to(outside)
        code, err = self.generate("./certs")
        self.assertEqual(code, 0, err)
        self.assertEqual(env_value(self.bundle, "CUSTOM_CA_DIR"), "./certs")
        self.assertNotIn("warning", err)

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_something_in_the_way_is_warned_about_not_fatal(self):
        nowhere = Path(self._tmp.name) / "not-mounted-yet"
        for name, value, make in (("dangling", "./certs", lambda b: (b / "certs").symlink_to(nowhere)),
                                  ("dangling parent", "./link/ca", lambda b: (b / "link").symlink_to(nowhere)),
                                  ("file", "./certs", lambda b: (b / "certs").write_text("x"))):
            with self.subTest(name):
                shutil.rmtree(self.bundle, ignore_errors=True)
                self.bundle.mkdir()
                make(self.bundle)
                code, err = self.generate(value)
                self.assertEqual(code, 0, err)
                self.assertIn(f"warning: --custom-ca-dir '{value}'", err)

    def test_climbing_out_of_the_bundle_is_refused(self):
        for value in ("../ca", "./certs/../../ca"):
            with self.subTest(value=value):
                code, err = self.generate(value)
                self.assertEqual(code, 1, err)
                self.assertIn("must stay inside the bundle directory", err)

    def test_unresolvable_home_does_not_fail_the_run(self):
        # No HOME and no passwd entry, as in some CI containers.
        no_home = mock.patch.object(Path, "expanduser", side_effect=RuntimeError("Could not determine home directory."))
        with no_home:
            code, err = self.generate("~/certs")
        self.assertEqual(code, 0, err)
        self.assertIn("wrote bundle", err)

    def test_warning_for_a_host_path_says_which_machine(self):
        code, err = self.generate((Path(self._tmp.name) / "missing").as_posix())
        self.assertEqual(code, 0, err)
        self.assertIn("does not exist on this machine", err)


class RegenerationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.bundle = Path(self._tmp.name) / "bundle"

    def tearDown(self):
        self._tmp.cleanup()

    def generate(self, *extra: str) -> tuple[int, str]:
        code, _, err = run("--edition", "enterprise", "--tls", "off", "--out", str(self.bundle), *extra)
        return code, err

    @unittest.skipIf(os.name == "nt", "Windows has no POSIX file modes")
    def test_env_is_private(self):
        self.assertEqual(self.generate()[0], 0)
        self.assertEqual(stat.S_IMODE((self.bundle / ".env").stat().st_mode), 0o600)

    def test_signing_secret_is_kept_then_rotated(self):
        self.assertEqual(self.generate()[0], 0)
        secret = env_value(self.bundle, "AGENTIC_SIGNING_SECRET")
        self.assertGreaterEqual(len(secret), 32)

        self.assertEqual(self.generate()[0], 0)
        self.assertEqual(env_value(self.bundle, "AGENTIC_SIGNING_SECRET"), secret)

        self.assertEqual(self.generate("--rotate-secrets")[0], 0)
        self.assertNotEqual(env_value(self.bundle, "AGENTIC_SIGNING_SECRET"), secret)

    def test_extraction_limits_survive_regeneration(self):
        self.assertEqual(self.generate()[0], 0)
        env = self.bundle / ".env"
        for key in ("AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_SIZE",
                    "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_MEMBERS"):
            self.assertNotIn(key, env.read_text())
        env.write_text(env.read_text() + "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_SIZE=2GB\n"
                       "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_MEMBERS=200000\n")
        for extra in ((), ("--force",), ("--rotate-secrets",)):
            with self.subTest(extra=extra):
                code, err = self.generate(*extra)
                self.assertEqual(code, 0, err)
                self.assertEqual(env_value(self.bundle, "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_SIZE"), "2GB")
                self.assertEqual(env_value(self.bundle, "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_MEMBERS"), "200000")

    def test_invalid_extraction_limits_are_not_replaced_by_defaults(self):
        self.assertEqual(self.generate()[0], 0)
        env = self.bundle / ".env"
        for size, members in (("", ""), ("invalid", "0")):
            with self.subTest(size=size, members=members):
                env.write_text(env.read_text() + f"AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_SIZE={size}\n"
                               f"AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_MEMBERS={members}\n")
                code, err = self.generate("--force")
                self.assertEqual(code, 0, err)
                self.assertEqual(env_value(self.bundle, "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_SIZE"), size)
                self.assertEqual(env_value(self.bundle, "AGENTIC_DISPATCHER_MAX_EXTRACTED_REPO_MEMBERS"), members)

    def test_user_edit_needs_force(self):
        self.assertEqual(self.generate()[0], 0)
        compose = self.bundle / "docker-compose.yaml"
        compose.write_text(compose.read_text() + "# my edit\n")

        code, err = self.generate()
        self.assertEqual(code, 1)
        self.assertIn("docker-compose.yaml", err)
        self.assertIn("# my edit", compose.read_text())

        self.assertEqual(self.generate("--force")[0], 0)
        self.assertNotIn("# my edit", compose.read_text())

    def test_manifest_entry_outside_the_bundle_is_refused(self):
        self.assertEqual(self.generate()[0], 0)
        outside = Path(self._tmp.name) / "outside.txt"
        outside.write_text("keep me\n")
        manifest_file = self.bundle / gen.MANIFEST_FILE
        manifest = json.loads(manifest_file.read_text())
        # With a matching checksum, remove_stale would otherwise delete it.
        manifest["files"]["../outside.txt"] = gen.sha256(outside.read_bytes())
        manifest_file.write_text(json.dumps(manifest))
        compose = self.bundle / "docker-compose.yaml"
        compose.write_text(compose.read_text() + "# my edit\n")

        code, err = self.generate("--force")
        self.assertEqual(code, 1)
        self.assertIn("'../outside.txt' resolves outside the bundle directory", err)
        self.assertEqual(outside.read_text(), "keep me\n")
        self.assertIn("# my edit", compose.read_text())  # refused before anything was written

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_bundle_file_symlinked_out_of_the_bundle_is_refused(self):
        self.assertEqual(self.generate()[0], 0)
        outside = Path(self._tmp.name) / "outside.yaml"
        outside.write_text("keep me\n")
        compose = self.bundle / "docker-compose.yaml"
        compose.unlink()
        compose.symlink_to(outside)

        code, err = self.generate("--force")
        self.assertEqual(code, 1)
        self.assertIn("'docker-compose.yaml' resolves outside the bundle directory", err)
        self.assertEqual(outside.read_text(), "keep me\n")

    @unittest.skipIf(os.name == "nt", "needs POSIX symlinks")
    def test_manifest_symlinked_out_of_the_bundle_is_refused_before_anything_is_written(self):
        self.assertEqual(self.generate()[0], 0)
        manifest_file = self.bundle / gen.MANIFEST_FILE
        outside = Path(self._tmp.name) / "outside.json"
        manifest_file.rename(outside)
        manifest_file.symlink_to(outside)
        compose = self.bundle / "docker-compose.yaml"
        compose.write_text(compose.read_text() + "# my edit\n")

        code, err = self.generate("--force")
        self.assertEqual(code, 1)
        self.assertIn(f"'{gen.MANIFEST_FILE}' resolves outside the bundle directory", err)
        self.assertIn("# my edit", compose.read_text())

    def test_relative_out_is_written_and_regenerated(self):
        cwd = os.getcwd()
        os.chdir(self._tmp.name)
        try:
            for attempt in ("first", "second"):
                code, _, err = run("--edition", "enterprise", "--tls", "off", "--out", "bundle")
                self.assertEqual(code, 0, f"{attempt} run: {err}")
        finally:
            os.chdir(cwd)
        self.assertTrue((self.bundle / "docker-compose.yaml").is_file())


class WindowsTest(unittest.TestCase):
    def test_runs_twice_with_an_ascii_default_encoding(self):
        # Windows reads text as cp1252 unless told otherwise, and the templates hold non-ASCII
        # characters; an ASCII default reproduces the failure on any OS.
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            for attempt in ("first", "second"):
                result = subprocess.run([sys.executable, str(SCRIPT_PATH), "--edition", "enterprise",
                                         "--tls", "off", "--out", str(bundle)], env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, f"{attempt} run: {result.stderr.decode(errors='replace')}")
            compose = (bundle / "docker-compose.yaml").read_bytes().decode("utf-8")
            self.assertIn("\u2014", compose)
            self.assertNotIn("\u00e2\u20ac", compose)

    def test_env_is_written_without_os_fchmod(self):
        # os.fchmod doesn't exist on Windows before Python 3.13.
        no_fchmod = mock.patch.object(os, "fchmod", create=True, side_effect=AttributeError("no os.fchmod"))
        with tempfile.TemporaryDirectory() as tmp, no_fchmod:
            code, _, err = run("--edition", "enterprise", "--tls", "off", "--out", str(Path(tmp) / "bundle"))
        self.assertEqual(code, 0, err)


class ZipDatabaseCaTest(unittest.TestCase):
    def test_instructions_import_the_database_ca_for_both_sides(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            self.assertIn("sslmode=verify-full", text)
            self.assertIn("the CA that signed it must be in both places below", text)
            self.assertNotIn("PKIX path building failed", text)
            self.assertNotIn("Failed to initialize database dialect", text)
            self.assertNotIn("### Zip install", text)
            self.assertNotIn("### Bundled SonarQube", text)
            self.assertIn("-alias database-ca", text)
            self.assertIn("The generator does not create it.", text)
            self.assertIn("The database connection stays TLS when this bundle disables TLS.", text)
            self.assertIn("Section 1 is enough for SonarQube to start and report UP.", text)
            self.assertIn("When this bundle has TLS, section 7 does too.", text)
            self.assertIn("SonarQube reports UP from section 1.", text)
            self.assertIn("With TLS, `agentic-proxy` waits for a healthy Vortex, so it doesn't start either until then.", text)
            self.assertIn("append these flags to any options you already set", text)
            self.assertIn("CUSTOM_CA_DIR", text)
            self.assertIn("-alias agentic-bundle-ca", text)
            self.assertNotIn('cp "$JAVA_HOME/lib/security/cacerts"', text.split("## 7.")[1])


class ZipDatabaseHostTest(unittest.TestCase):
    def test_instructions_split_the_database_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            self.assertIn("for the orchestrator", text)
            self.assertIn("use the host that resolves on the zip machine", text)
            self.assertIn("sonar.jdbc.url=jdbc:postgresql://<host-that-resolves-on-the-zip-machine>:", text)
            self.assertIn("Put both names on the database certificate", text)
            self.assertNotIn("UnknownHostException", text)
            self.assertNotIn("connection is refused", text)
            self.assertNotIn("### Bundled SonarQube", text)


class ZipTruststoreAndSigningTest(unittest.TestCase):
    def test_instructions_use_a_writable_truststore_and_load_the_signing_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            self.assertNotIn("/opt/sonarqube-truststore.jks", text)
            self.assertNotIn("/home/<you>", text)
            self.assertIn("~/.sonarqube/sonarqube-truststore.jks", text)
            self.assertIn("if [ ! -e ~/.sonarqube/sonarqube-truststore.jks ]; then", text)
            self.assertIn("<absolute-path-of-~/.sonarqube/sonarqube-truststore.jks>", text)
            self.assertIn("use the absolute path", text)
            self.assertIn("only when that file does not exist yet", text)
            self.assertNotIn("does not expand", text)
            self.assertNotIn("Permission denied", text)
            signing = text.split("## 5. Signing key", 1)[1].split("## 6.", 1)[0]
            self.assertIn("read `AGENTIC_SIGNING_SECRET` from `.env`", signing)
            self.assertIn("AGENTIC_SIGNING_SECRET=$(sed -n 's/^AGENTIC_SIGNING_SECRET=//p' .env)", signing)
            self.assertIn("`image:` of the `orchestrator` service", signing)
            self.assertIn("use the absolute path of `~/.sonarqube/agentic-signing`", signing)
            self.assertIn("<absolute-path-of-~/.sonarqube/agentic-signing>", signing)
            self.assertNotIn("angle brackets", signing)
            self.assertNotIn("signing-init", signing)
            start = text.split("## 6. Start order", 1)[1].split("## 7.", 1)[0]
            self.assertIn("is not a recognized system property is expected", start)
            self.assertIn("Leave the property in `sonar.properties`", start)

    def test_tls_trust_section_has_a_windows_keytool_one_liner(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            trust = text.split("## 7.", 1)[1]
            self.assertIn("On Windows, run it as one line", trust)
            self.assertIn('-file "<this bundle>\\tls\\ca.crt" -keystore C:\\sonarqube\\sonarqube-truststore.jks', trust)


class ZipProxyCheckTest(unittest.TestCase):
    def test_proxy_check_uses_the_certificate_name_on_this_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "sonarqube-tls-proxy" / "README.md").read_text()
            self.assertIn(
                "curl --cacert tls/ca.crt --resolve host.docker.internal:9443:127.0.0.1 "
                "https://host.docker.internal:9443/api/system/status",
                text)
            self.assertNotIn("### Zip install", text)
            self.assertNotIn("### Bundled SonarQube", text)
            self.assertIn("From this directory, on the machine that hosts SonarQube", text)
            self.assertNotIn("Copy this directory to the SonarQube machine", text)
            instructions = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            self.assertIn("start it from that directory", instructions)
            self.assertNotIn("copy the directory there", instructions)


class ZipStorageS3Test(unittest.TestCase):
    def test_s3_lists_the_storage_properties(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-s3.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            for prefix in ("sonar.agentic.storage", "sonar.agentic.orchestrator.storage"):
                self.assertIn(f"{prefix}.type=S3", text)
                self.assertIn(f"{prefix}.bucket=acme-agentic-jobs", text)
                self.assertIn(f"{prefix}.region=eu-west-1", text)
                self.assertNotIn(f"{prefix}.access-key=", text)
                self.assertNotIn(f"{prefix}.secret-key=", text)
            self.assertNotIn("FILESYSTEM", text)
            self.assertNotIn("<the --s3-access-key", text)
            self.assertIn("section 5 still needs bash and Docker", text)
            self.assertIn("Section 1 needs no Docker", text)
            self.assertNotIn("sections 1 and 5 still need", text)
            self.assertIn("AWS default credential chain", text)
            self.assertIn("`endpoint` is empty for AWS S3", text)

    def test_s3_with_keys_and_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-s3.json"),
                               "--s3-endpoint", "https://minio.internal:9000",
                               "--s3-access-key", "ak", "--s3-secret-key", "sk", "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            for prefix in ("sonar.agentic.storage", "sonar.agentic.orchestrator.storage"):
                self.assertIn(f"{prefix}.access-key=<the --s3-access-key you passed to generate.py>", text)
                self.assertIn(f"{prefix}.secret-key=<the --s3-secret-key you passed to generate.py>", text)
            self.assertNotIn("`endpoint` is empty for AWS S3", text)
            self.assertIn("S3-compatible service", text)
            self.assertNotIn("AWS default credential chain", text)


class KitWithoutDockerTest(unittest.TestCase):
    def test_own_nginx_is_documented_for_windows_with_relative_cert_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-nfs-tls.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            kit = bundle / "sonarqube-tls-proxy"
            conf = (kit / "nginx" / "sonarqube-tls.conf").read_text()
            self.assertIn("ssl_certificate     sonarqube-tls/tls.crt;", conf)
            self.assertNotIn("/etc/nginx", conf)
            readme = (kit / "README.md").read_text()
            self.assertIn("nginx.exe -t", readme)
            self.assertIn("include C:/path/to/sonarqube-tls-proxy/nginx/sonarqube-tls.conf;", readme)
            self.assertIn("icacls", readme)
            self.assertIn("use your own nginx instead", (bundle / "ZIP-INSTRUCTIONS.md").read_text())


class ZipTlsOffTest(unittest.TestCase):
    def test_disabled_bundle_tls_leaves_the_database_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            code, _, err = run("--profile", str(SCRIPT_PATH.parent / "profiles" / "none-s3.json"),
                               "--out", str(bundle))
            self.assertEqual(code, 0, err)
            text = (bundle / "ZIP-INSTRUCTIONS.md").read_text()
            self.assertIn("sslmode=verify-full", text)
            self.assertIn("The database connection stays TLS when this bundle disables TLS.", text)
            self.assertIn("Section 1 is enough for SonarQube to start and report UP.", text)
            self.assertIn("SonarQube reports UP from section 1.", text)
            self.assertIn("TLS is disabled between SonarQube and the containers.", text)
            self.assertIn("Those connections are plain HTTP.", text)
            self.assertIn("The database connection in section 1 stays TLS.", text)
            self.assertNotIn("every hop is plain HTTP", text)
            self.assertNotIn("sonarqube-tls-proxy", text)
            self.assertNotIn("-alias agentic-bundle-ca", text)
            self.assertNotIn("`agentic-proxy` waits for a healthy Vortex", text)


class SandboxRuntimeTest(unittest.TestCase):
    def test_readme_selects_runc_on_desktop(self):
        text = (SCRIPT_PATH.parent / "README.md").read_text()
        edition_none = text.split("### Using your existing SonarQube", 1)[1].split("## TLS", 1)[0]
        self.assertIn("pass `--sandbox runc` and `--host-gateway off`", edition_none)
        bundled = text.split("### Bundled SonarQube", 1)[1]
        self.assertIn("trusts only the public CAs in its image", bundled)
        self.assertIn("`--custom-ca-dir` is read by the orchestrator", bundled)
        self.assertNotIn("Both containers use `--db-host` and trust only the public CAs", text)
        sandbox = text.split("- **`runc`**:", 1)[1].split("- **", 1)[0]
        self.assertIn("pass `--sandbox runc`", sandbox)
        self.assertIn("also pass `--host-gateway off`", sandbox)
        database = text.split("**To your database**", 1)[1].split("### Zip install", 1)[0]
        self.assertIn("including when", database)
        self.assertIn("`--tls` is `off`", database)
        self.assertIn("`--tls` changes the connection between SonarQube and the containers.", database)


@unittest.skipIf(os.name == "nt", "needs POSIX sh")
class TlsProxyEntrypointTest(unittest.TestCase):
    def _run_entrypoint(self, server_name: str | None) -> str:
        entrypoint = SCRIPT_PATH.parent / "tls-proxy" / "entrypoint.sh"
        template = SCRIPT_PATH.parent / "tls-proxy" / "nginx.conf.template"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert_dir = root / "tls"
            cert_dir.mkdir()
            nginx_conf = root / "nginx.conf"
            stub = root / "docker-entrypoint.sh"
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
            script = root / "entrypoint.sh"
            patched = (
                entrypoint.read_text(encoding="utf-8")
                .replace("TARGET=/etc/nginx/nginx.conf", f"TARGET={nginx_conf}")
                .replace("CERT_DIR=/tls", f"CERT_DIR={cert_dir}")
                .replace("TEMPLATE=/etc/nginx/nginx.conf.template", f"TEMPLATE={template}")
                .replace("exec /docker-entrypoint.sh", f"exec {stub}")
            )
            script.write_text(patched, encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("TLS_")}
            if server_name is not None:
                env["TLS_SERVER_NAME"] = server_name
            proc = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text = gen.openssl(str(cert_dir), "x509", "-in", "tls.crt", "-noout", "-text")
            for line in text.splitlines():
                if "DNS:" in line or "IP Address:" in line:
                    return line.strip()
            raise AssertionError(f"no SAN line found in certificate:\n{text}")

    def test_ipv4_server_name_uses_ip_san(self):
        san = self._run_entrypoint("192.168.1.10")
        entries = [part.strip() for part in san.split(",")]
        self.assertIn("IP Address:192.168.1.10", entries)
        self.assertNotIn("DNS:192.168.1.10", entries)
        self.assertIn("DNS:localhost", entries)
        self.assertIn("IP Address:127.0.0.1", entries)

    def test_loopback_ipv4_server_name_is_not_added_as_dns_or_duplicated(self):
        san = self._run_entrypoint("127.0.0.1")
        entries = [part.strip() for part in san.split(",")]
        self.assertNotIn("DNS:127.0.0.1", entries)
        self.assertEqual(entries.count("IP Address:127.0.0.1"), 1)
        self.assertIn("DNS:localhost", entries)

    def test_hostname_and_default_server_name_keep_dns_san(self):
        san = self._run_entrypoint("sonarqube.example.com")
        entries = [part.strip() for part in san.split(",")]
        self.assertIn("DNS:sonarqube.example.com", entries)
        self.assertIn("DNS:localhost", entries)
        self.assertIn("IP Address:127.0.0.1", entries)

        default_san = self._run_entrypoint(None)
        default_entries = [part.strip() for part in default_san.split(",")]
        self.assertEqual(default_entries.count("DNS:localhost"), 1)
        self.assertEqual(default_entries.count("IP Address:127.0.0.1"), 1)


if __name__ == "__main__":
    unittest.main()
