<!--
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
-->

# 🐸 Artifactory Publishing

<!-- prettier-ignore-start -->
<!-- markdownlint-disable-next-line MD013 -->
[![Linux Foundation](https://img.shields.io/badge/Linux-Foundation-blue)](https://linuxfoundation.org/) [![Source Code](https://img.shields.io/badge/GitHub-100000?logo=github&logoColor=white&color=blue)](https://github.com/lfreleng-actions/artifactory-publish-action) [![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
<!-- prettier-ignore-end -->

Publishes files to a JFrog Artifactory repository through its REST API.
The default `maven` format uploads a Maven tree such as the `m2repo` a
`mvn deploy -DaltDeploymentRepository=...::file:...` writes; `generic`
uploads an unfiltered directory tree.

## artifactory-publish-action

## No staging

Artifactory has no Nexus 2 style staging repositories: no open, close,
rule checks or drop. The tag-driven release lane needs none either: a
signed tag triggers the release build, which uploads straight to the
release repository, and the GitHub release records the result.

So this action has one job, upload, and works for snapshot and release
repositories alike. Where a project still wants a holding area, upload
to a separate repository and promote with a copy:

```bash
jf rt copy "libs-staging-local/org/example/app/1.0.0/*" \
  "libs-release-local/" --flat=false
```

Artifactory cannot publish to Maven Central; use a Central Portal
publisher for that.

## Usage Example

<!-- markdownlint-disable MD013 MD046 -->

```yaml
steps:
  - name: 'Publish to Artifactory'
    # yamllint disable-line rule:line-length
    uses: lfreleng-actions/artifactory-publish-action@c3a53e158f0b6dbc722dfc913cc93e7fa1454ce0  # v0.0.1
    with:
      artifactory_url: ${{ vars.ARTIFACTORY_URL }}
      access_token: ${{ secrets.ARTIFACTORY_ACCESS_TOKEN }}
      repository_name: 'libs-release-local'
      files_path: 'm2repo'
```

### Tag-driven release

A signed tag triggers the build; `mvn deploy` writes to a local
directory, then the action uploads that tree. Uploads go file by file:
a failed step can leave a partial version behind; `failed_files` lists
all selected files that were not uploaded, including files not attempted
after a run-level failure. Re-running with the default policy skips
identical files and publishes missing ones. Maven trees containing
`maven-metadata.xml` may refresh that file on a re-run, which requires
Delete permission; plan for this on every re-run and future release.

The action does not check tag signatures, and `tags: ['v*']` matches by
name, so any push of a `v*` tag runs this job. Enforce signing
outside the action: restrict who can create `v*` tags with a tag
ruleset, and verify the signature in the workflow before building, as
the first step below does. Its keyring is empty apart from the release
signers' public keys, held in the `RELEASE_SIGNING_KEYS` repository
or environment variable. A valid signature from any key in that
keyring would pass `git tag -v`, so the step also requires the signing
key's primary fingerprint to appear in `RELEASE_SIGNING_FINGERPRINTS`,
one per line, spaces and case ignored.

```yaml
on:
  push:
    tags: ['v*']

jobs:
  release:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      # yamllint disable-line rule:line-length
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          persist-credentials: false

      # Keys come from a protected variable, not the checkout:
      # a tag creator controls the tagged tree
      - name: 'Verify the tag signature'
        env:
          RELEASE_KEYS: ${{ vars.RELEASE_SIGNING_KEYS }}
          RELEASE_FINGERPRINTS: ${{ vars.RELEASE_SIGNING_FINGERPRINTS }}
        run: |
          GNUPGHOME="$(mktemp -d)"
          export GNUPGHOME
          printf '%s\n' "$RELEASE_KEYS" | gpg --batch --import
          git fetch --force origin "+${GITHUB_REF}:${GITHUB_REF}"
          # The tag must still name the commit this job checked out
          test "$(git rev-parse "${GITHUB_REF}^{commit}")" = "${GITHUB_SHA}"
          # Verify, keeping GnuPG's status lines, which go to stderr;
          # VALIDSIG's last field is the primary key's fingerprint
          status="$(git verify-tag --raw "${GITHUB_REF_NAME}" 2>&1 >/dev/null)"
          signer="$(awk '$2 == "VALIDSIG" { n++; fp = $NF }
            END { if (n == 1) print toupper(fp) }' <<< "$status")"
          if [ -z "$signer" ]; then
            echo '::error::No single valid signature on the tag'
            exit 1
          fi
          allowed="$(tr -d ' \t\r' <<< "$RELEASE_FINGERPRINTS" |
            tr '[:lower:]' '[:upper:]')"
          if ! grep -qxF -- "$signer" <<< "$allowed"; then
            echo "::error::Tag signed by $signer, not a listed release key"
            exit 1
          fi

      - name: 'Build and deploy to a local directory'
        run: |
          mvn -B deploy \
            -DaltDeploymentRepository="local::file:${PWD}/m2repo"

      - name: 'Publish to Artifactory'
        # yamllint disable-line rule:line-length
        uses: lfreleng-actions/artifactory-publish-action@c3a53e158f0b6dbc722dfc913cc93e7fa1454ce0  # v0.0.1
        with:
          artifactory_url: ${{ vars.ARTIFACTORY_URL }}
          access_token: ${{ secrets.ARTIFACTORY_ACCESS_TOKEN }}
          repository_name: 'libs-release-local'
          files_path: 'm2repo'
```

### Dry run

Lists what would upload, with no token and no network requests; useful
on pull requests.

```yaml
- name: 'Preview Artifactory upload'
  # yamllint disable-line rule:line-length
  uses: lfreleng-actions/artifactory-publish-action@c3a53e158f0b6dbc722dfc913cc93e7fa1454ce0  # v0.0.1
  with:
    artifactory_url: ${{ vars.ARTIFACTORY_URL }}
    repository_name: 'libs-release-local'
    files_path: 'm2repo'
    dry_run: 'true'
```

<!-- markdownlint-enable MD013 MD046 -->

## Existing files and token permissions

The access token needs Deploy on the target repository. By default,
`if_exists: skip_identical` compares remote and local SHA-256 checksums:
the action leaves identical files untouched, so re-running a generic tree
or a Maven tree without metadata succeeds with Deploy permission alone.
`if_exists: overwrite` uploads over existing files and needs Delete
permission. In a JFrog project, the Developer role grants Deploy but
not Delete.

`if_exists: fail` fails for any existing path. `skip_identical` skips an
identical file but fails if its contents differ; `overwrite` uploads
files regardless of whether their contents match.

Maven uploads `maven-metadata.xml`; Maven deploys commonly update its
`lastUpdated` value, including on re-runs. Under the default
`skip_identical` policy, the action uploads changed metadata so
Artifactory can keep the new version list. A Maven tree containing this
file needs Delete permission on re-runs and later releases.
`if_exists: fail` still fails when metadata already exists.

## Inputs

<!-- markdownlint-disable MD013 -->

| Name              | Required | Default          | Description                                      |
| ----------------- | -------- | ---------------- | ------------------------------------------------ |
| artifactory_url   | True     |                  | JFrog platform URL, must use `https://`          |
| repository_name   | True     |                  | Target repository key, e.g. `libs-release-local` |
| files_path        | True     |                  | Directory holding files to upload                |
| access_token      | False    |                  | Token; required unless `dry_run` is `true`       |
| upload_path       | False    | `''`             | Path prefix within the repository                |
| dry_run           | False    | `false`          | Preview without network requests                 |
| repository_format | False    | `maven`          | `maven` or `generic`                             |
| file_pattern      | False    | `*`              | Filename glob required for selection             |
| if_exists         | False    | `skip_identical` | `fail`, `skip_identical` or `overwrite`          |
| summary           | False    | `true`           | Write a GitHub Actions step summary              |

<!-- markdownlint-enable MD013 -->

Under `maven`, checksum files (`*.md5`, `*.sha1`, `*.sha256`,
`*.sha512`) never upload; Artifactory computes its own. Signatures
(`*.asc`) do upload. `generic` does not exclude checksum files.

`files_path` is a literal path: `~`, a leading `-`, spaces and glob
characters carry no special meaning. The tree must hold regular files
and directories, nothing else; the action rejects symlinks and other special
files, and names containing a newline, before any upload, dry runs
included. A symlink above `files_path` is fine.

The action matches `file_pattern` against each filename and keeps each
selected file's directory layout. A dry run performs no network request and
does not need a token; each selected result has outcome `previewed`.
Before a live upload, the action checks that the target repository
exists and is not remote. `repository_format: maven` accepts Artifactory's
`maven`, `gradle`, `ivy` and `sbt` package types, which use Maven layout;
`generic` requires Artifactory's `generic` package type.
The action retries connection and server errors up to four attempts,
waiting 2, 4 and 8 seconds between retries, but does not retry client errors.
Socket operations time out after 30 seconds, and each HTTP request has a
300-second deadline for upload streaming and response reads. Each retry
attempt gets its own deadline; retry delays do not consume it.

## Outputs

<!-- markdownlint-disable MD013 -->

| Name                  | Description                                                              |
| --------------------- | ------------------------------------------------------------------------ |
| outcome               | `published`, `already_present`, `previewed`, `partial` or `failed`       |
| selected_count        | Number of selected files                                                 |
| already_present_count | Number of identical files skipped                                        |
| not_attempted_count   | Files not attempted after a run-level failure                            |
| results_path          | Path to a JSON array with one result object per selected file            |
| results               | The same one-line JSON when it fits the combined output limit            |
| publication_count     | Number of files uploaded                                                 |
| published_files       | JSON array of uploaded repository paths                                  |
| failed_count          | Number of selected files not uploaded, including not attempted           |
| failed_files          | JSON array of selected repository paths not uploaded                     |
| dry_run_count         | Number of files previewed, else 0                                        |

<!-- markdownlint-enable MD013 -->

Each results object contains `id`, source-relative `source`, repository
`destination`, `outcome`, and nullable `digest`, `reason`, and `detail`
fields. Item outcomes are `previewed`, `published`, `already_present`,
`failed` or `not_attempted`; published items carry a `sha256:<hex>` digest.
HTTP status and transport details appear in `detail`; `reason` uses codes
such as `exists_identical`, `exists_different`, `run_stopped`,
`transfer_failed`, `rejected` and `remote_state_unknown`. The action writes
the results file on every exit path and omits inline `results` if all action
outputs would exceed GitHub's UTF-16 output budget. Outputs count files, with
the selected count equal to published, already-present, and not-uploaded
files; `not_attempted_count` is the subset of not-uploaded files not
reached after a run-level failure. For a dry run, `dry_run_count` equals
`selected_count` instead.

The action attempts every selected file and fails the step if any item
fails. The outcome is `partial` when successful files coexist with failed
or not-attempted files, and `failed` when the run has no published or
already-present files. A run-level failure before uploads marks the
selection `not_attempted`. An empty selection fails. An identical re-run
succeeds with outcome `already_present` and does not upload those files.

## Compared with nexus-publish-action

Input and output names match
[nexus-publish-action](https://github.com/lfreleng-actions/nexus-publish-action)
where the concept exists in both. These differ on purpose:

- No `permit_fail` or `fail_fast`: a release must not pass with a
  partial upload, so any failed file fails the step.
- `file_pattern` selects matching filenames; Maven checksum files remain
  excluded while generic uploads include them.
- No `upload_attempts` or `retry_delay` inputs: requests use four
  attempts with 2, 4 and 8 seconds between retries.
- No staging inputs; see [No staging](#no-staging).

## Notes

- The action uses Python 3.12 and the standard library. It does not
  install `jf`, export `JFROG_CLI_*` variables or otherwise change the
  caller's job environment. It needs egress to the configured
  `artifactory_url` directly or through a CONNECT proxy. Set
  `HTTPS_PROXY`/`https_proxy` to an `http://` or `https://` proxy URL
  in the job or step environment. `ALL_PROXY`/`all_proxy` is the
  fallback; `NO_PROXY`/`no_proxy` bypasses the proxy for matching hosts.
  For an `https://` proxy, the action verifies both the proxy and
  Artifactory certificates using Python's default trust store. To use
  private CAs, set `SSL_CERT_FILE` to a CA bundle that trusts both.
  It does not need egress to `releases.jfrog.io`.
- The action ignores the caller's `JF_*` and `JFROG_CLI_*` variables.
- `scripts/publish.sh` runs on Bash 3.2 or later with GNU or BSD tools,
  including macOS `/bin/bash`; it remains for its separate cleanup
  issue and is no longer called by the action.
- Test locally with
  `python3 -m unittest discover -s tests -p 'test_*.py'`. The legacy
  `bash tests/test_publish.sh` and `bash tests/test_cli.sh` checks still
  exercise the unchanged shell publisher and real JFrog CLI.
- The live upload test in `testing.yaml` runs when the repository sets
  the `ARTIFACTORY_URL` and `ARTIFACTORY_REPOSITORY` repository
  variables, plus the `ARTIFACTORY_ACCESS_TOKEN` secret in the
  `integration-auto` environment. It uploads a unique test version,
  checks it, then deletes it. Without Delete permission the cleanup
  warns and leaves the test version behind.
