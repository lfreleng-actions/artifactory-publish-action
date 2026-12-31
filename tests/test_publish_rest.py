# SPDX-FileCopyrightText: 2026 Copilot <223556219+Copilot@users.noreply.github.com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the standard-library Artifactory REST publisher."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest
from typing import ClassVar, cast, final, override

from tests.artifactory_rest_fixture import (
    ArtifactoryFixture,
    ArtifactoryHandler,
    ConnectProxyFixture,
    make_server_tls,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLISHER = ROOT / "scripts" / "publish.py"


@final
class RestPublisherTests(unittest.TestCase):
    """Exercise publisher behavior against a local TLS server."""

    fixture: ClassVar[ArtifactoryFixture]
    proxy: ClassVar[ConnectProxyFixture]
    tls_proxy: ClassVar[ConnectProxyFixture]
    tls_proxy_trust: ClassVar[pathlib.Path]

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.temp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
            dir=ROOT / "tests"
        )
        self.temp_path: pathlib.Path = pathlib.Path(self.temp.name)
        self.source: pathlib.Path = self.temp_path / "files"
        self.output: pathlib.Path = self.temp_path / "github-output"
        self.summary: pathlib.Path = self.temp_path / "summary"

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.fixture = ArtifactoryFixture(ROOT / "tests")
        target = ("127.0.0.1", cls.fixture.server.server_address[1])
        cls.proxy = ConnectProxyFixture(target)
        proxy_certs = cls.fixture.cert.parent / "proxy"
        proxy_certs.mkdir()
        tls_context, proxy_cert = make_server_tls(proxy_certs, "DNS:localhost")
        cls.tls_proxy_trust = proxy_certs / "trusted.pem"
        _ = cls.tls_proxy_trust.write_bytes(
            cls.fixture.cert.read_bytes() + proxy_cert.read_bytes()
        )
        cls.tls_proxy = ConnectProxyFixture(target, tls_context)

    @classmethod
    @override
    def tearDownClass(cls) -> None:
        cls.tls_proxy.close()
        cls.proxy.close()
        cls.fixture.close()

    @override
    def setUp(self) -> None:
        self.temp.cleanup()
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.temp_path = pathlib.Path(self.temp.name)
        self.source = self.temp_path / "files"
        self.source.mkdir()
        _ = (self.source / "artifact.jar").write_bytes(b"jar-content")
        self.output = self.temp_path / "github-output"
        self.summary = self.temp_path / "summary"
        ArtifactoryHandler.requests = []
        ArtifactoryHandler.stored = {}
        ArtifactoryHandler.repository = {"rclass": "local", "packageType": "maven"}
        ArtifactoryHandler.repository_missing = False
        ArtifactoryHandler.status_queues = {}
        ArtifactoryHandler.omit_sha256 = False
        ArtifactoryHandler.drop_put_response = False
        ArtifactoryHandler.response_delay = 0
        ArtifactoryHandler.response_trickle_delay = 0
        ArtifactoryHandler.truncated_responses = 0

    @override
    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_publisher(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        self.assertTrue(
            PUBLISHER.exists(), "REST publisher has not been implemented yet"
        )
        env = os.environ.copy()
        env.update(
            {
                "INPUT_ARTIFACTORY_URL": self.fixture.url,
                "INPUT_REPOSITORY_NAME": "repo",
                "INPUT_FILES_PATH": str(self.source),
                "INPUT_ACCESS_TOKEN": "test-token",
                "INPUT_UPLOAD_PATH": "",
                "INPUT_DRY_RUN": "false",
                "INPUT_REPOSITORY_FORMAT": "maven",
                "INPUT_FILE_PATTERN": "*",
                "INPUT_IF_EXISTS": "skip_identical",
                "INPUT_SUMMARY": "false",
                "GITHUB_OUTPUT": str(self.output),
                "GITHUB_STEP_SUMMARY": str(self.summary),
                "RUNNER_TEMP": str(self.temp_path),
                "SSL_CERT_FILE": str(self.fixture.cert),
            }
        )
        env.update(overrides)
        return subprocess.run(
            ["python3", "-I", str(PUBLISHER)],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def outputs(self) -> dict[str, str]:
        values: dict[str, str] = {}
        if not self.output.exists():
            return values
        lines = self.output.read_text(encoding="utf-8").splitlines()
        index = 0
        while index < len(lines):
            key, separator, value = lines[index].partition("=")
            if separator:
                values[key] = value
            index += 1
        return values

    def result_items(self) -> list[dict[str, object]]:
        path = pathlib.Path(self.outputs()["results_path"])
        value = cast(
            list[object],
            json.loads(path.read_text(encoding="utf-8")),
        )
        items: list[dict[str, object]] = []
        for raw_item in value:
            if not isinstance(raw_item, dict):
                self.fail("results file must contain an array of objects")
            raw_fields = cast(dict[object, object], raw_item)
            item: dict[str, object] = {}
            for key, field_value in raw_fields.items():
                if not isinstance(key, str):
                    self.fail("result object keys must be strings")
                item[key] = field_value
            items.append(item)
        return items

    def assert_counts_consistent(self) -> None:
        outputs = self.outputs()
        items = self.result_items()
        self.assertEqual(int(outputs["selected_count"]), len(items))
        self.assertEqual(
            int(outputs["already_present_count"]),
            sum(item["outcome"] == "already_present" for item in items),
        )
        self.assertEqual(
            int(outputs["not_attempted_count"]),
            sum(item["outcome"] == "not_attempted" for item in items),
        )
        self.assertEqual(
            int(outputs["publication_count"]),
            sum(item["outcome"] == "published" for item in items),
        )
        self.assertEqual(
            int(outputs["failed_count"]),
            sum(item["outcome"] in ("failed", "not_attempted") for item in items),
        )
        self.assertEqual(
            int(outputs["selected_count"]),
            int(outputs["already_present_count"])
            + int(outputs["publication_count"])
            + int(outputs["failed_count"])
            + int(outputs["dry_run_count"]),
        )
        self.assertLessEqual(
            int(outputs["not_attempted_count"]),
            int(outputs["failed_count"]),
        )
        required_fields = {
            "id",
            "source",
            "destination",
            "outcome",
            "digest",
            "reason",
            "detail",
        }
        for item in items:
            self.assertEqual(set(item), required_fields)
            self.assertNotIn("path", item)
            self.assertNotIn("message", item)
            if item["outcome"] == "already_present":
                self.assertEqual(item["reason"], "exists_identical")
            if item["reason"] is not None:
                self.assertIn(
                    item["reason"],
                    {
                        "exists_identical",
                        "exists_different",
                        "run_stopped",
                        "transfer_failed",
                        "rejected",
                        "remote_state_unknown",
                    },
                )

    def test_validation_rejects_bad_inputs_before_network(self) -> None:
        cases = (
            {"INPUT_DRY_RUN": "maybe"},
            {"INPUT_ARTIFACTORY_URL": "http://example.test"},
            {"INPUT_ARTIFACTORY_URL": "https://."},
            {"INPUT_ARTIFACTORY_URL": "https://bad..host"},
            {"INPUT_ARTIFACTORY_URL": "https://-bad.host"},
            {"INPUT_ACCESS_TOKEN": "bad\u200btoken"},
            {"INPUT_ARTIFACTORY_URL": "https://example.test:99999"},
            {"INPUT_REPOSITORY_NAME": "../bad"},
            {"INPUT_UPLOAD_PATH": "/absolute"},
            {"INPUT_UPLOAD_PATH": "one/../two"},
            {"INPUT_UPLOAD_PATH": "org//path"},
            {"INPUT_REPOSITORY_FORMAT": "helm"},
            {"INPUT_IF_EXISTS": "sometimes"},
            {"INPUT_SUMMARY": "maybe"},
            {"INPUT_FILES_PATH": ""},
            {"INPUT_FILES_PATH": str(self.temp_path / "missing")},
        )
        for overrides in cases:
            result = self.run_publisher(**overrides)
            self.assertNotEqual(result.returncode, 0, overrides)
            self.assertEqual(ArtifactoryHandler.requests, [], overrides)
            outputs = self.outputs()
            self.assertEqual(outputs["outcome"], "failed")
            self.assertEqual(outputs["selected_count"], "0")
            self.assertEqual(outputs["already_present_count"], "0")
            self.assertEqual(outputs["not_attempted_count"], "0")
            self.assertEqual(outputs["publication_count"], "0")
            self.assertEqual(outputs["failed_count"], "0")
            self.assertEqual(outputs["dry_run_count"], "0")
            self.assertEqual(self.result_items(), [])

    def test_https_proxy_environment_is_honored(self) -> None:
        self.proxy.server.requests.clear()
        proxy_url = self.proxy.url.replace(
            "http://", "http://proxy-user:proxy-pass@", 1
        )
        result = self.run_publisher(
            HTTPS_PROXY=proxy_url,
            https_proxy=proxy_url,
            ALL_PROXY="",
            all_proxy="",
            NO_PROXY="",
            no_proxy="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.proxy.server.requests), 3)
        expected_prefix = (
            f"CONNECT 127.0.0.1:{self.fixture.server.server_address[1]} HTTP/1.1\r\n"
        ).encode()
        self.assertTrue(
            all(
                request.startswith(expected_prefix)
                for request in self.proxy.server.requests
            )
        )
        self.assertTrue(
            all(
                b"Proxy-Authorization: Basic cHJveHktdXNlcjpwcm94eS1wYXNz\r\n"
                in request
                for request in self.proxy.server.requests
            )
        )
        self.assertEqual(len(ArtifactoryHandler.requests), 3)

    @unittest.expectedFailure
    def test_publish_through_tls_connect_proxy(self) -> None:
        self.tls_proxy.server.requests.clear()
        content = b"jar-content" * 10000
        _ = (self.source / "artifact.jar").write_bytes(content)
        proxy_url = self.tls_proxy.url.replace(
            "127.0.0.1", "proxy-user:proxy-pass@localhost", 1
        )
        result = self.run_publisher(
            HTTPS_PROXY="",
            https_proxy=proxy_url,
            ALL_PROXY="",
            all_proxy="",
            NO_PROXY="",
            no_proxy="",
            SSL_CERT_FILE=str(self.tls_proxy_trust),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.tls_proxy.server.requests), 3)
        for connect_request in self.tls_proxy.server.requests:
            self.assertIn(
                b"Proxy-Authorization: Basic cHJveHktdXNlcjpwcm94eS1wYXNz\r\n",
                connect_request,
            )
            self.assertNotIn(b"Bearer test-token", connect_request)
        for request in ArtifactoryHandler.requests:
            self.assertEqual(request["authorization"], "Bearer test-token")
            self.assertNotIn(
                "Proxy-Authorization", cast(dict[str, str], request["headers"])
            )
        self.assertEqual(
            ArtifactoryHandler.stored,
            {"/artifactory/repo/artifact.jar": content},
        )

    @unittest.expectedFailure
    def test_tls_connect_proxy_verifies_both_hostnames(self) -> None:
        for endpoint in ("proxy", "origin"):
            with self.subTest(endpoint=endpoint):
                self.tls_proxy.server.requests.clear()
                proxy_url, origin_url = self.tls_proxy.url, self.fixture.url
                if endpoint == "origin":
                    proxy_url = proxy_url.replace("127.0.0.1", "localhost", 1)
                    origin_url = origin_url.replace("127.0.0.1", "localhost", 1)
                result = self.run_publisher(
                    HTTPS_PROXY=proxy_url,
                    https_proxy="",
                    ALL_PROXY=proxy_url,
                    all_proxy=proxy_url,
                    NO_PROXY="",
                    no_proxy="",
                    INPUT_ARTIFACTORY_URL=origin_url,
                    SSL_CERT_FILE=str(self.tls_proxy_trust),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("certificate verify failed", result.stderr)
                self.assertEqual(ArtifactoryHandler.requests, [])
                self.assertEqual(
                    bool(self.tls_proxy.server.requests), endpoint == "origin"
                )

    def test_no_proxy_bypasses_https_proxy(self) -> None:
        self.proxy.server.requests.clear()
        result = self.run_publisher(
            HTTPS_PROXY=self.proxy.url,
            https_proxy=self.proxy.url,
            ALL_PROXY="",
            all_proxy="",
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.proxy.server.requests, [])
        self.assertEqual(len(ArtifactoryHandler.requests), 3)

    def test_missing_token_and_invalid_format_fail_before_requests(self) -> None:
        for overrides in (
            {"INPUT_ACCESS_TOKEN": ""},
            {"INPUT_REPOSITORY_FORMAT": "unsupported"},
        ):
            result = self.run_publisher(**overrides)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            self.assertEqual(self.outputs()["outcome"], "failed")

    def test_filesystem_validation_rejects_symlink_and_newline_name(self) -> None:
        outside = self.temp_path / "outside"
        _ = outside.write_text("outside", encoding="utf-8")
        (self.source / "link").symlink_to(outside)
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "link").unlink()
        directory_link = self.temp_path / "linked-directory"
        directory_link.symlink_to(self.source, target_is_directory=True)
        (self.source / "directory-link").symlink_to(
            directory_link, target_is_directory=True
        )
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "directory-link").unlink()
        _ = (self.source / "bad\nname").write_text("bad", encoding="utf-8")
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "bad\nname").unlink()
        os.mkfifo(self.source / "pipe")
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        (self.source / "pipe").unlink()
        newline_root = self.temp_path / "line\nbreak"
        newline_root.mkdir()
        (newline_root / "file").touch()
        result = self.run_publisher(INPUT_FILES_PATH=str(newline_root))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])

    def test_filesystem_validation_rejects_control_characters(self) -> None:
        for character in ("\t", "\r"):
            file_path = self.source / f"bad{character}file"
            file_path.touch()
            result = self.run_publisher()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            file_path.unlink()

            directory = self.source / f"bad{character}directory"
            directory.mkdir()
            (directory / "file").touch()
            result = self.run_publisher()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(ArtifactoryHandler.requests, [])
            (directory / "file").unlink()
            directory.rmdir()

    def test_symlinked_source_root_is_canonicalized(self) -> None:
        link = self.temp_path / "source-link"
        link.symlink_to(self.source, target_is_directory=True)
        result = self.run_publisher(
            INPUT_FILES_PATH=str(link),
            INPUT_DRY_RUN="true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["selected_count"], "1")
        self.assertEqual(ArtifactoryHandler.requests, [])

    def test_maven_and_generic_selection(self) -> None:
        _ = (self.source / "artifact.jar.sha1").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.md5").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.sha256").write_text("sum", encoding="utf-8")
        _ = (self.source / "artifact.jar.sha512").write_text("sum", encoding="utf-8")
        _ = (self.source / "signature.asc").write_text("sig", encoding="utf-8")
        result = self.run_publisher(INPUT_DRY_RUN="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [item["source"] for item in self.result_items()],
            ["artifact.jar", "signature.asc"],
        )
        self.assertEqual(self.outputs()["outcome"], "previewed")
        result = self.run_publisher(
            INPUT_DRY_RUN="true", INPUT_REPOSITORY_FORMAT="generic"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [item["source"] for item in self.result_items()],
            [
                "artifact.jar",
                "artifact.jar.md5",
                "artifact.jar.sha1",
                "artifact.jar.sha256",
                "artifact.jar.sha512",
                "signature.asc",
            ],
        )

    def test_dry_run_needs_no_token_and_makes_no_request(self) -> None:
        result = self.run_publisher(
            INPUT_DRY_RUN="true",
            INPUT_ACCESS_TOKEN="irrelevant\ntoken",
            INPUT_SUMMARY="true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ArtifactoryHandler.requests, [])
        self.assertEqual(self.outputs()["outcome"], "previewed")
        self.assertEqual(self.outputs()["selected_count"], "1")
        self.assertEqual(self.result_items()[0]["outcome"], "previewed")
        self.assert_counts_consistent()
        self.assertEqual(
            self.outputs()["results"],
            pathlib.Path(self.outputs()["results_path"])
            .read_text(encoding="utf-8")
            .strip(),
        )
        self.assertIn("Outcome: **previewed**", self.summary.read_text())
        summary_text = self.summary.read_text()
        self.assertIn(
            f"Target: <code>{self.fixture.url}/artifactory/repo</code>",
            summary_text,
        )
        self.assertIn("Mode: **preview**", summary_text)
        self.assertIn("Not attempted files: 0", summary_text)
        self.assertIn("Previewed files: 1", summary_text)

    def test_validation_failure_writes_requested_failure_summary(self) -> None:
        result = self.run_publisher(
            INPUT_ACCESS_TOKEN="",
            INPUT_SUMMARY="true",
            INPUT_UPLOAD_PATH="org/team",
        )
        self.assertNotEqual(result.returncode, 0)
        summary_text = self.summary.read_text(encoding="utf-8")
        self.assertIn("Target: <code>unavailable", summary_text)
        self.assertIn("Mode: **live**", summary_text)
        self.assertIn("Selected files: 0", summary_text)
        self.assertIn("Not attempted files: 0", summary_text)
        self.assertIn("Previewed files: 0", summary_text)
        self.assertIn("Not uploaded files: 0", summary_text)

    def test_validation_failure_summary_does_not_expose_url_credentials(self) -> None:
        result = self.run_publisher(
            INPUT_ARTIFACTORY_URL=(
                "https://user:password@example.test/?token=query-secret"
            ),
            INPUT_ACCESS_TOKEN="",
            INPUT_SUMMARY="true",
        )
        self.assertNotEqual(result.returncode, 0)
        summary_text = self.summary.read_text(encoding="utf-8")
        self.assertNotIn("user", summary_text)
        self.assertNotIn("password", summary_text)
        self.assertNotIn("query-secret", summary_text)
        self.assertIn("Target: <code>unavailable", summary_text)

    def test_empty_selection_fails_and_sets_outputs(self) -> None:
        result = self.run_publisher(INPUT_FILE_PATTERN="*.pom")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(ArtifactoryHandler.requests, [])
        self.assertEqual(self.outputs()["outcome"], "failed")
        self.assertEqual(self.outputs()["selected_count"], "0")

    def test_repository_missing_or_wrong_type_stops_before_upload(self) -> None:
        for missing, metadata in (
            (True, {"rclass": "local", "packageType": "maven"}),
            (False, {"rclass": "remote", "packageType": "maven"}),
            (False, {"rclass": "local", "packageType": "generic"}),
        ):
            ArtifactoryHandler.requests = []
            ArtifactoryHandler.repository_missing = missing
            ArtifactoryHandler.repository = metadata
            result = self.run_publisher(INPUT_SUMMARY="true")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(
                any(
                    request["method"] == "PUT"
                    for request in ArtifactoryHandler.requests
                )
            )
            self.assertEqual(self.outputs()["not_attempted_count"], "1")
            self.assertEqual(self.outputs()["failed_count"], "1")
            self.assertEqual(
                json.loads(self.outputs()["failed_files"]),
                ["repo/artifact.jar"],
            )
            self.assertEqual(self.result_items()[0]["outcome"], "not_attempted")
            self.assertIn(
                "Not attempted files: 1",
                self.summary.read_text(encoding="utf-8"),
            )

    def test_maven_format_accepts_gradle_repository(self) -> None:
        ArtifactoryHandler.repository = {"rclass": "local", "packageType": "gradle"}

        result = self.run_publisher()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["outcome"], "published")
        self.assertTrue(
            any(request["method"] == "PUT" for request in ArtifactoryHandler.requests)
        )

    def test_identical_and_different_existing_files_obey_all_policies(self) -> None:
        target = "/artifactory/repo/artifact.jar"
        local = b"jar-content"
        for policy, remote, expected, success in (
            ("skip_identical", local, "already_present", True),
            ("fail", local, "failed", False),
            ("overwrite", local, "published", True),
            ("skip_identical", b"different", "failed", False),
            ("fail", b"different", "failed", False),
            ("overwrite", b"different", "published", True),
        ):
            ArtifactoryHandler.requests = []
            ArtifactoryHandler.stored = {target: remote}
            result = self.run_publisher(INPUT_IF_EXISTS=policy)
            self.assertEqual(result.returncode == 0, success, result.stderr)
            item = self.result_items()[0]
            self.assertEqual(item["outcome"], expected)
            if expected == "failed":
                self.assertIn(
                    str(item["reason"]),
                    ("exists_identical", "exists_different"),
                )
            if expected == "published":
                self.assertEqual(
                    item["digest"],
                    "sha256:" + hashlib.sha256(local).hexdigest(),
                )
            self.assert_counts_consistent()

    def test_partial_outcome_reports_successes_and_failures(self) -> None:
        _ = (self.source / "second.jar").write_bytes(b"second")
        ArtifactoryHandler.stored = {"/artifactory/repo/artifact.jar": b"different"}
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.outputs()["outcome"], "partial")
        self.assertEqual(self.outputs()["publication_count"], "1")
        self.assertEqual(self.outputs()["failed_count"], "1")
        self.assert_counts_consistent()

    def test_default_policy_updates_different_maven_metadata(self) -> None:
        metadata = self.source / "org" / "example" / "app" / "maven-metadata.xml"
        metadata.parent.mkdir(parents=True)
        _ = metadata.write_bytes(b"<metadata>new version</metadata>")
        ArtifactoryHandler.stored = {
            "/artifactory/repo/org/example/app/maven-metadata.xml": (
                b"<metadata>old version</metadata>"
            )
        }

        result = self.run_publisher()

        self.assertEqual(result.returncode, 0, result.stderr)
        item = next(
            item
            for item in self.result_items()
            if item["source"] == "org/example/app/maven-metadata.xml"
        )
        self.assertEqual(item["outcome"], "published")
        self.assertIn(
            "/artifactory/repo/org/example/app/maven-metadata.xml",
            [
                request["path"]
                for request in ArtifactoryHandler.requests
                if request["method"] == "PUT"
            ],
        )
        self.assert_counts_consistent()

    def test_default_policy_skips_identical_maven_metadata(self) -> None:
        metadata = self.source / "org" / "example" / "app" / "maven-metadata.xml"
        metadata.parent.mkdir(parents=True)
        content = b"<metadata>same version</metadata>"
        _ = metadata.write_bytes(content)
        target = "/artifactory/repo/org/example/app/maven-metadata.xml"
        ArtifactoryHandler.stored = {target: content}

        result = self.run_publisher()

        self.assertEqual(result.returncode, 0, result.stderr)
        item = next(
            item
            for item in self.result_items()
            if item["source"] == "org/example/app/maven-metadata.xml"
        )
        self.assertEqual(item["outcome"], "already_present")
        self.assertNotIn(
            target,
            [
                request["path"]
                for request in ArtifactoryHandler.requests
                if request["method"] == "PUT"
            ],
        )
        self.assert_counts_consistent()

    def test_retry_attempts_get_independent_deadlines(self) -> None:
        program = """
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
publish_rest.REQUEST_DEADLINE_SECONDS = 0.05
publish_rest.RETRY_ATTEMPTS = 2
publish_rest.RETRY_DELAYS = (0.01,)
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=Path(sys.argv[3]),
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
attempts = 0

def request_once(method, target, headers, body_path, reconcile_upload, started_at):
    global attempts
    attempts += 1
    time.sleep(0.03)
    if time.monotonic() - started_at >= publish_rest.REQUEST_DEADLINE_SECONDS:
        raise TimeoutError("request deadline exceeded")
    return publish_rest.Response(500 if attempts == 1 else 200, b"")

with patch.object(client, "_request_once", side_effect=request_once):
    response = client.request("GET", "api/repositories/repo")
assert response.status == 200
assert attempts == 2
"""
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_overwrite_does_not_require_remote_sha256(self) -> None:
        ArtifactoryHandler.stored = {"/artifactory/repo/artifact.jar": b"older-content"}
        ArtifactoryHandler.omit_sha256 = True
        result = self.run_publisher(INPUT_IF_EXISTS="overwrite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.result_items()[0]["outcome"], "published")

    def test_uncertain_upload_is_reconciled_before_retry(self) -> None:
        ArtifactoryHandler.drop_put_response = True
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.outputs()["outcome"], "published")
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            1,
        )
        self.assertEqual(self.result_items()[0]["outcome"], "published")

    def test_uncertain_upload_with_unavailable_checksum_is_not_retried(self) -> None:
        ArtifactoryHandler.drop_put_response = True
        ArtifactoryHandler.omit_sha256 = True
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            1,
        )
        item = self.result_items()[0]
        self.assertEqual(item["outcome"], "failed")
        self.assertEqual(item["reason"], "remote_state_unknown")

    def test_non_utf8_filename_is_encoded_as_original_filesystem_bytes(self) -> None:
        encoded_path = os.fsencode(self.source) + b"/bad-\xff.jar"
        descriptor = os.open(encoded_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            _ = os.write(descriptor, b"non-utf8")
        finally:
            os.close(descriptor)
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        upload = next(
            request["path"]
            for request in ArtifactoryHandler.requests
            if request["method"] == "PUT" and "bad-%FF" in str(request["path"])
        )
        self.assertIsInstance(upload, str)
        self.assertIn("bad-%FF.jar", str(upload))
        result_sources = [item["source"] for item in self.result_items()]
        self.assertIn(os.fsdecode(b"bad-\xff.jar"), result_sources)

    def test_inline_results_respect_combined_utf16_output_budget(self) -> None:
        for index in range(1300):
            name = f"{index:04d}" + "x" * 150
            (self.source / name).touch()
        result = self.run_publisher(INPUT_DRY_RUN="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = self.outputs()
        results_json = (
            pathlib.Path(outputs["results_path"]).read_text(encoding="utf-8").strip()
        )
        self.assertEqual(outputs["selected_count"], "1301")
        self.assertEqual(outputs["results"], "")
        self.assertLess(len(results_json.encode("utf-8")), 1_000_000)
        combined_output_size = sum(
            len(f"{key}={value}\n".encode("utf-16-le"))
            for key, value in {**outputs, "results": results_json}.items()
        )
        self.assertGreater(combined_output_size, 1_000_000)

    def test_request_has_an_overall_deadline(self) -> None:
        ArtifactoryHandler.response_delay = 0.2
        program = """
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
publish_rest.REQUEST_DEADLINE_SECONDS = 0.05
publish_rest.RETRY_ATTEMPTS = 1
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=Path(sys.argv[3]),
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
try:
    client.request("GET", "api/repositories/repo")
except publish_rest.RequestFailure:
    raise SystemExit(0)
raise SystemExit(1)
"""
        env = os.environ.copy()
        env["SSL_CERT_FILE"] = str(self.fixture.cert)
        started = time.monotonic()
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source),
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_get_respects_the_configured_socket_timeout(self) -> None:
        ArtifactoryHandler.response_delay = 0.2
        program = """
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
publish_rest.SOCKET_TIMEOUT_SECONDS = 0.05
publish_rest.REQUEST_DEADLINE_SECONDS = 1
publish_rest.RETRY_ATTEMPTS = 1
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=Path(sys.argv[3]),
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
started = time.monotonic()
try:
    client.request("GET", "api/repositories/repo")
except publish_rest.RequestFailure:
    pass
else:
    raise SystemExit("idle GET exceeded the configured socket timeout")
assert time.monotonic() - started < 0.15
"""
        env = os.environ.copy()
        env["SSL_CERT_FILE"] = str(self.fixture.cert)
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source),
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tls_handshake_uses_the_bounded_active_socket(self) -> None:
        program = """
import socket
import sys
import time
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import publish_transport

active_socket = [None]

class RawSocket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def connect(self, address):
        time.sleep(0.05)

    def close(self):
        pass

class TLSSocket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def do_handshake(self):
        assert active_socket[0] is self

class TLSContext:
    def wrap_socket(self, request_socket, *, server_hostname, do_handshake_on_connect):
        assert do_handshake_on_connect is False
        return tls_socket

raw_socket = RawSocket()
tls_socket = TLSSocket()
connection = publish_transport.DeadlineHTTPSConnection(
    "example.invalid",
    443,
    context=TLSContext(),
    timeout=1.0,
    deadline_at=time.monotonic() + 0.2,
    active_socket=active_socket,
)
with patch.object(
    publish_transport.socket,
    "getaddrinfo",
    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))],
), patch.object(publish_transport.socket, "socket", return_value=raw_socket):
    connection.connect()

assert active_socket[0] is tls_socket
assert tls_socket.timeouts[0] < raw_socket.timeouts[0] - 0.02
"""
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deadline_interrupt_does_not_close_connection_from_timer_thread(
        self,
    ) -> None:
        program = """
import sys
from pathlib import Path
from urllib.parse import urlsplit
from unittest import mock

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
source = Path(sys.argv[3])
parsed = urlsplit(url)
publish_rest.RETRY_ATTEMPTS = 1
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=source.parent,
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)

class RequestSocket:
    interrupted = False

    def shutdown(self, how):
        self.interrupted = True

    def settimeout(self, value):
        pass

class Response:
    status = 500
    length = 0

    def read(self, size):
        return b""

connections = []
timers = []

class Connection:
    def __init__(self, active_socket):
        self.sock = RequestSocket()
        self.close_count = 0
        self.active_socket = active_socket
        self.active_socket[0] = self.sock
        connections.append(self)

    def putrequest(self, *args, **kwargs):
        pass

    def putheader(self, *args):
        pass

    def endheaders(self):
        timers[0].fire()

    def send(self, chunk):
        if self.sock is None:
            raise AttributeError("connection socket was cleared")
        if self.sock.interrupted:
            raise BrokenPipeError("deadline interrupted sending")

    def getresponse(self):
        return Response()

    def close(self):
        self.close_count += 1
        self.sock = None

class Timer:
    def __init__(self, interval, function, args):
        self.function = function
        self.args = args
        timers.append(self)

    def start(self):
        pass

    def cancel(self):
        pass

    def fire(self):
        self.function(*self.args)

def create_connection(*args, **kwargs):
    return Connection(kwargs["active_socket"])

with mock.patch(
    "publish_rest.DeadlineHTTPSConnection", side_effect=create_connection
), mock.patch("publish_rest.threading.Timer", Timer):
    checksums = client._checksums(source)
    try:
        client.request(
            "PUT",
            "repo/artifact.jar",
            body_path=source,
            checksums=checksums,
        )
    except publish_rest.RequestFailure:
        pass
    else:
        raise SystemExit("interrupted request unexpectedly succeeded")

connection = connections[0]
if connection.close_count != 1:
    raise SystemExit("timer thread closed the connection")
if connection.sock is not None:
    raise SystemExit("request thread did not close the connection")
"""
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source / "artifact.jar"),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_socket_creation_failure_tries_next_address(self) -> None:
        program = """
import errno
import socket
import sys
import time
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import publish_transport

active_socket = [None]

class RawSocket:
    def settimeout(self, value):
        pass

    def connect(self, address):
        pass

    def close(self):
        pass

class TLSSocket:
    def settimeout(self, value):
        pass

    def do_handshake(self):
        pass

class TLSContext:
    def wrap_socket(self, request_socket, *, server_hostname, do_handshake_on_connect):
        return tls_socket

raw_socket = RawSocket()
tls_socket = TLSSocket()
connection = publish_transport.DeadlineHTTPSConnection(
    "example.invalid",
    443,
    context=TLSContext(),
    timeout=1.0,
    deadline_at=time.monotonic() + 1.0,
    active_socket=active_socket,
)
addresses = [
    (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 443, 0, 0)),
    (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443)),
]
with patch.object(
    publish_transport.socket, "getaddrinfo", return_value=addresses
), patch.object(
    publish_transport.socket,
    "socket",
    side_effect=[OSError(errno.EAFNOSUPPORT, "unsupported family"), raw_socket],
) as create_socket:
    connection.connect()

assert create_socket.call_count == 2
assert active_socket[0] is tls_socket
"""
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_request_deadline_bounds_slow_hostname_resolution(self) -> None:
        program = """
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
publish_rest.REQUEST_DEADLINE_SECONDS = 0.1
publish_rest.RETRY_ATTEMPTS = 1
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=Path(sys.argv[3]),
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
real_getaddrinfo = socket.getaddrinfo

def slow_getaddrinfo(*args, **kwargs):
    time.sleep(1)
    return real_getaddrinfo(*args, **kwargs)

started = time.monotonic()
with patch("publish_rest.socket.getaddrinfo", side_effect=slow_getaddrinfo):
    try:
        client.request("GET", "api/repositories/repo")
    except publish_rest.RequestFailure:
        pass
    else:
        raise SystemExit("slow hostname resolution unexpectedly succeeded")
assert time.monotonic() - started < 0.5
"""
        env = os.environ.copy()
        env["SSL_CERT_FILE"] = str(self.fixture.cert)
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source),
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_request_deadline_interrupts_a_trickling_response(self) -> None:
        ArtifactoryHandler.response_trickle_delay = 0.03
        program = """
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
publish_rest.REQUEST_DEADLINE_SECONDS = 0.15
publish_rest.RETRY_ATTEMPTS = 1
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=Path(sys.argv[3]),
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
try:
    client.request("GET", "api/repositories/repo")
except publish_rest.RequestFailure:
    raise SystemExit(0)
raise SystemExit(1)
"""
        env = os.environ.copy()
        env["SSL_CERT_FILE"] = str(self.fixture.cert)
        started = time.monotonic()
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source),
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_client_error_with_trickling_body_is_not_retried(self) -> None:
        ArtifactoryHandler.status_queues = {"PUT": [400]}
        ArtifactoryHandler.response_trickle_delay = 0.1
        program = """
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
parsed = urlsplit(url)
source = Path(sys.argv[3])
publish_rest.SOCKET_TIMEOUT_SECONDS = 0.05
publish_rest.RETRY_ATTEMPTS = 4
publish_rest.RETRY_DELAYS = (0, 0, 0)
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=source.parent,
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
checksums = client._checksums(source)
response = client.request(
    "PUT",
    "repo/artifact.jar",
    body_path=source,
    checksums=checksums,
    reconcile_upload=("api/storage/repo/artifact.jar", checksums["sha256"]),
)
raise SystemExit(0 if response.status == 400 else 1)
"""
        env = os.environ.copy()
        env["SSL_CERT_FILE"] = str(self.fixture.cert)
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source / "artifact.jar"),
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            1,
        )
        self.assertFalse(
            any(
                request["method"] == "GET" and "/api/storage/" in str(request["path"])
                for request in ArtifactoryHandler.requests
            )
        )

    def test_early_client_rejection_after_send_failure_is_not_retried(self) -> None:
        program = """
import sys
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, sys.argv[1])
import publish_rest

url = sys.argv[2]
source = Path(sys.argv[3])
parsed = urlsplit(url)
client = publish_rest.RestClient(
    publish_rest.Config(
        url=url,
        host=parsed.hostname or "",
        port=parsed.port or 443,
        base_path="",
        repository="repo",
        source=source.parent,
        upload_path="",
        dry_run=False,
        token="test-token",
        repository_format="maven",
        file_pattern="*",
        if_exists="skip_identical",
        summary=False,
    )
)
connection = mock.MagicMock()
connection.sock = None
response = mock.MagicMock()
response.status = 403
connection.getresponse.return_value = response
with mock.patch(
    "publish_rest.DeadlineHTTPSConnection", return_value=connection
) as constructor:
    with mock.patch.object(
        client, "_send_body", side_effect=BrokenPipeError("early rejection")
    ):
        checksums = client._checksums(source)
        result = client.request(
            "PUT",
            "repo/artifact.jar",
            body_path=source,
            checksums=checksums,
            reconcile_upload=(
                "api/storage/repo/artifact.jar",
                checksums["sha256"],
            ),
        )
if result.status != 403:
    raise SystemExit(f"expected HTTP 403, got {result.status}")
if constructor.call_count != 1 or connection.getresponse.call_count != 1:
    raise SystemExit("the rejected upload was retried or reconciled")
if response.read.called:
    raise SystemExit("the rejected response body was read")
"""
        result = subprocess.run(
            [
                "python3",
                "-c",
                program,
                str(ROOT / "scripts"),
                self.fixture.url,
                str(self.source / "artifact.jar"),
            ],
            cwd=ROOT,
            env=os.environ.copy(),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_upload_sends_bearer_and_all_checksum_headers(self) -> None:
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        request = next(
            entry for entry in ArtifactoryHandler.requests if entry["method"] == "PUT"
        )
        self.assertEqual(request["authorization"], "Bearer test-token")
        request_headers = request["headers"]
        if not isinstance(request_headers, dict):
            self.fail("request headers must be an object")
        raw_headers = cast(dict[str, str], request_headers)
        headers = {key.lower(): value for key, value in raw_headers.items()}
        content = b"jar-content"
        self.assertEqual(
            headers["x-checksum-sha256"], hashlib.sha256(content).hexdigest()
        )
        self.assertEqual(headers["x-checksum-sha1"], hashlib.sha1(content).hexdigest())
        self.assertEqual(headers["x-checksum"], hashlib.md5(content).hexdigest())
        self.assertEqual(request["body"], content)
        self.assertTrue(
            all(
                item["authorization"] == "Bearer test-token"
                for item in ArtifactoryHandler.requests
            )
        )
        self.assertEqual(self.outputs()["outcome"], "published")
        self.assertEqual(
            self.result_items()[0]["digest"],
            "sha256:" + hashlib.sha256(content).hexdigest(),
        )
        self.assert_counts_consistent()

    def test_retries_server_errors_but_not_client_errors(self) -> None:
        ArtifactoryHandler.status_queues = {"PUT": [503, 201]}
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            2,
        )
        ArtifactoryHandler.requests = []
        ArtifactoryHandler.stored = {}
        ArtifactoryHandler.status_queues = {"PUT": [400]}
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            sum(request["method"] == "PUT" for request in ArtifactoryHandler.requests),
            1,
        )
        self.assertEqual(self.result_items()[0]["outcome"], "failed")

    def test_retries_a_truncated_sized_response(self) -> None:
        ArtifactoryHandler.truncated_responses = 1
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        repository_checks = [
            request
            for request in ArtifactoryHandler.requests
            if request["path"] == "/artifactory/api/repositories/repo"
        ]
        self.assertEqual(len(repository_checks), 2)
        self.assertEqual(self.outputs()["outcome"], "published")

    def test_each_path_segment_is_percent_encoded(self) -> None:
        _ = (self.source / "a #&.jar").write_bytes(b"unusual")
        result = self.run_publisher(INPUT_UPLOAD_PATH="prefix")
        self.assertEqual(result.returncode, 0, result.stderr)
        upload = next(
            request["path"]
            for request in ArtifactoryHandler.requests
            if request["method"] == "PUT"
        )
        if not isinstance(upload, str):
            self.fail("request path must be a string")
        self.assertIn("/prefix/a%20%23%26.jar", upload)

    def test_output_values_are_injection_safe_and_secret_is_not_logged(self) -> None:
        name = "::warning::not-a-command.txt"
        (self.source / "artifact.jar").unlink()
        _ = (self.source / name).write_bytes(b"safe")
        result = self.run_publisher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("test-token"), 1)
        self.assertTrue(result.stdout.startswith("::add-mask::test-token\n"))
        output = self.output.read_text(encoding="utf-8")
        self.assertNotIn("test-token", output)
        self.assertNotIn("\n::warning::not-a-command.txt", output)
        self.assertEqual(self.result_items()[0]["source"], name)

    def test_outputs_are_written_on_failure_and_counts_match_items(self) -> None:
        ArtifactoryHandler.repository_missing = True
        result = self.run_publisher()
        self.assertNotEqual(result.returncode, 0)
        outputs = self.outputs()
        for key in (
            "outcome",
            "selected_count",
            "already_present_count",
            "not_attempted_count",
            "results_path",
            "published_files",
            "failed_files",
        ):
            self.assertIn(key, outputs)
        self.assert_counts_consistent()


if __name__ == "__main__":
    _ = unittest.main()
