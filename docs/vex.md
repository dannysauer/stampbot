# Record a vulnerability that doesn't affect Stampbot

Image scanners report every vulnerable package in the container, including
packages Stampbot never runs. When a finding can't affect Stampbot, record that
in the OpenVEX document instead of suppressing it. CI stops failing on it, and
anyone who pulls a release image can see why it doesn't apply.

Stampbot keeps one OpenVEX v0.2.0 document, `.openvex.json`, at the repository
root.

- Trivy reads it through `.trivy-vex.yaml` in the pull request, push, and
  scheduled scans.
- The release workflow attests it to the image with `cosign attest --type
  openvex` and publishes it as a release asset, such as
  `stampbot-1.11.9.vex.json`. The
  [release verification guide](release-verification.md) shows how to check it.

Record findings in `.openvex.json`. The repository has no `.trivyignore`: an
ignore entry would only quiet this repository's scanner, while a VEX statement
travels with the image to everyone downstream.

## Before you start

Confirm the finding really doesn't affect Stampbot. A statement says Stampbot
isn't affected, so it needs evidence, not a guess. Check:

- whether Stampbot's code or a runtime dependency in `requirements.txt` loads
  the vulnerable library or calls the vulnerable function;
- whether an attacker can reach that code with input they control.

If you can show neither, fix the finding by updating the dependency or the base
image instead.

If Stampbot is affected and no fix exists yet, a `not_affected` statement would
be false. Add a statement with `"status": "under_investigation"` and an
`action_statement` that says what will resolve it. That status doesn't suppress
the finding, so a CRITICAL or HIGH one keeps failing the `Security Scan (PR)`
check on every pull request until it's fixed. That's intended: an unfixed
vulnerability that affects Stampbot needs a maintainer's decision, not a quiet
scanner.

The scheduled security scan reports medium findings in the run summary.
Download the `medium-findings` artifact within 14 days to see package names,
installed versions and available fixes. These findings need manual review.
They do not trigger automatic issues, VEX changes or a failed PR check.

## Review what the scheduled scan proposes

The scheduled scan asks Claude whether each new high or critical finding affects
Stampbot. Claude sees the finding and a fixed description of the app, not
Stampbot's code, so treat its answer as a draft. There are three results:

- A finding it judges unaffected goes into the
  `chore(security): update VEX statements from scheduled scan` pull request.
- A finding it judges affected becomes a `Security: CVE-… affects stampbot`
  issue.
- A finding it can't settle becomes a `Security: Manual review needed for CVE-…`
  issue. A failed API call does too, and the issue says what went wrong.

Check each statement in the pull request against the steps above before merging
it. You can edit a statement on the pull request's branch, because later scans
keep your edits to what the scan proposed. If an edit leaves the file invalid,
the scan fails until you fix it.

To reject a statement, delete it from the branch and open an issue with the
`security` label and the vulnerability ID in its title. Without that issue, the
next scan assesses the finding again.

The scan leaves a finding alone while the pull request or an open `security`
issue covers it. If the pull request conflicts with `main`, copy any edits you
want to keep, then close it. The next scan assesses those findings again and
opens a new one.

The description Claude works from is in
[`assessor.py`](../tools/vex-triage/src/vex_triage/assessor.py). Update it when
Stampbot starts parsing a new kind of input, running another program, or
connecting to another service.

### Give the scan an API key

Add a repository secret named `ANTHROPIC_API_KEY` that holds a Claude API key.
Create the key in its own workspace and set a spend limit there. Without the
secret, every new high or critical finding becomes a manual review issue.

## Add a statement

1. Find the vulnerability ID and the package URL Trivy reported. Drop the
   `@version` and any `?qualifiers` from the package URL, leaving, for example,
   `pkg:deb/debian/libsqlite3-0`.
2. Add a statement to the `statements` array in `.openvex.json`:

   ```json
   {
     "vulnerability": {
       "@id": "https://nvd.nist.gov/vuln/detail/CVE-2026-119373",
       "name": "CVE-2026-119373",
       "description": "sqlite: Denial of service via heap-based buffer overflow in FTS5"
     },
     "products": [{"@id": "pkg:deb/debian/libsqlite3-0"}],
     "status": "not_affected",
     "justification": "vulnerable_code_not_in_execute_path",
     "impact_statement": "Why Stampbot can't reach the vulnerable code, with evidence."
   }
   ```

   If a statement for the same vulnerability already exists and its reasoning
   holds for this package, add the package to its `products` list instead.
3. Choose the `justification` that matches your evidence:

   | Justification | Use when |
   | --- | --- |
   | `component_not_present` | The package isn't in the image at all. |
   | `vulnerable_code_not_present` | The package is present, but not the vulnerable part, such as a daemon built from the same source package. |
   | `vulnerable_code_not_in_execute_path` | The vulnerable code is present, but Stampbot never loads or calls it. |
   | `vulnerable_code_cannot_be_controlled_by_adversary` | Stampbot runs the code, but only with input an attacker can't influence. |
   | `inline_mitigations_already_exist` | Something else in the image or deployment blocks the attack. |

4. Write the `impact_statement` for a stranger auditing the image. Say what
   the package is doing in the image, what the attack needs, and why Stampbot
   doesn't provide it.
5. Increase the top-level `version` by one and set `timestamp` to the current
   UTC time, such as `2026-11-03T10:48:18Z`.

## Check the result

Confirm the file is still valid JSON and that your statement is present:

```bash
jq -e '.statements[] | select(.vulnerability.name == "CVE-2026-119373")' .openvex.json
```

The command prints the statement and exits with status 0. A non-zero status
means the file didn't parse or the statement is missing.

CI also checks the structure of every statement. With
[uv](https://docs.astral.sh/uv/) installed, you can run the same check. It exits
with status 0 and prints no problems when the document is valid:

```bash
uv run --locked --project tools/vex-triage vex-triage validate .openvex.json
```

Then push the change. The `Security Scan (PR)` check reruns Trivy with the
updated document. It passes once every CRITICAL or HIGH finding is fixed or
covered by a `not_affected` statement.
