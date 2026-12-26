# Operate Stampbot

Use this runbook when Stampbot is unhealthy, unready, or not changing a review
as expected. Keep one GitHub delivery ID throughout an investigation so logs,
responses, and metrics describe the same input.

## Upgrade from Stampbot 1.12.7

Chart 0.14.8 runs Stampbot 1.12.7 by default. If you're moving to 3.x,
you can check the author filter separately by deploying 2.1.0 first
(chart 1.1.0). This intermediate step is optional.

Stampbot 1.12.7 reads `allowed_users` and `allowed_teams`. It ignores
`allowed_authors`. If a policy relies on that key alone, an older replica
won't apply the restriction. Keep the older keys through the rollout and
for as long as you might roll back to 1.12.7.

For example, to limit label approvals to PRs opened by Renovate, use
this line in the existing policy during the transition.

```toml
allowed_users = ["renovate[bot]"]
```

Keep any other intended users and teams. In 2.x and 3.x, setting any author
key in a file replaces all service defaults for authors. Check the
[effective policy](#inspect-repository-policy) and verify an eligible PR
and an ineligible PR in a test repository. The filter checks the person or
App that opened the PR. ChatOps has its own permission check.

Once every replica and rollback target runs 2.x or later, you can
[move the entries to `allowed_authors`](repository-policy.md#author-entries).
If you're continuing to 3.x, complete the checks below.

## Upgrade from Stampbot 2.x to 3.x

Prepare callers and policy files while 2.x is still running. The updated
forms work on both versions, so you can keep them if you roll back.
Record the current image, deployment revision and values before changing
the service. Have a test repository ready with automatic merging disabled.

### Update comments and webhook relays

Check scripts and comment templates as well as instructions for reviewers.
In 2.x this comment can request an approval. In 3.x Stampbot ignores it.

```text
@stampbot approve after checking the build
```

Post a new comment with the command alone on the first line, starting at
the left margin. Put the explanation on the next line.

```text
@stampbot approve
I checked the build.
```

Editing a comment won't run the command. This applies to both PR
conversation and review comments. If you relay webhooks, preserve the signed
body. The sender and comment author must match by GitHub ID and login.
See [ChatOps](reference.md#chatops) for custom command rules.

### Validate the settings that each repository inherits

Check the service's [policy defaults](service-settings.md#service-wide-policy-defaults),
then [validate each policy file](#inspect-repository-policy) with the target
version. Include the organization's `.github` repository. An invalid policy
stops automation for the repositories that use it.

- Use unquoted `true` or `false` for `auto_approve_on_label`, `reapprove`
  and `chatops_enabled`. For example, change `reapprove = "false"` to
  `reapprove = false` if you want reapproval off.
- Use arrays of nonblank strings for labels and commands. Empty arrays
  are valid. An array containing an empty string is invalid.
- Count `approval_labels` and `required_labels` separately. Each allows
  100 entries, including duplicates. Remove duplicates before dropping
  any distinct labels.

Allow the configured policy cache interval to expire before testing edits
on running replicas. The default is 300 seconds.

### Prepare for incomplete dismissals

Check how your webhook relay and alerts handle HTTP 500. If Stampbot can't
complete an explicit dismissal, 3.x returns that status with
`error_code` set to `dismiss_failed`. This can happen on label removal or
an unapprove command. Stampbot doesn't schedule a retry.

> [!WARNING]
> Redelivering a dismissal can remove a newer approval. Check the current
> reviews and whether the request still applies before you
> [redeliver the event](#follow-one-github-delivery).

### Deploy and verify

1. [Verify the release](release-verification.md). Chart 2.0.0 defaults to
   Stampbot 3.0.0 and chart 2.1.0 defaults to 3.1.0. Check for image overrides before you
   [upgrade the chart](../charts/stampbot/README.md#upgrade-the-release)
   or [deploy to Cloud Run](deploy-gcp-cloudrun.md).
2. [Check the process](#check-the-process) on every replica. Confirm
   `GET /` reports the target version and `/ready` reports
   `checks.configured` as `true`. Readiness alone doesn't prove that
   GitHub can reach the App.
3. In the test repository, send a new `@stampbot help` comment if ChatOps
   is enabled. Expect a reply. If you use labels, add an approval label
   to an eligible PR and confirm the review names the current commit.
   Remove the label and confirm the review is dismissed.
4. Stop if a policy fails to load, an expected review is missing or
   an unexpected review appears. [Roll back](#roll-back) to the recorded
   revision, then check existing reviews. Rolling back the service doesn't
   undo reviews it already submitted.

## Enable allowed_approvers on Stampbot 3.1 or later

Stampbot 3.0.0 and earlier ignore `allowed_approvers`. Keep existing review
requirements in place throughout the upgrade. No policy change is required
to retain the current behavior.

1. Record the current policy and image. [Verify the release](release-verification.md)
   and deploy Stampbot 3.1.0 or later. Chart 2.1.0 defaults to 3.1.0.
   Check image overrides and [confirm the version](#check-the-process)
   on every replica before changing policy.
2. In a test repository with automatic merging off, set
   [allowed approvers](repository-policy.md#allowed-approvers). List any
   App that should still request approvals by its full `[bot]` login.
   Confirm that the installation has Members read access if you use teams.
   Wait for the configured policy cache to expire (300 seconds by default).
3. On an eligible, unapproved PR, have an unlisted user apply the approval
   label. Expect no review. Remove it, then have a listed user apply it.
   Expect a review on the current commit. Push another commit and confirm
   that Stampbot issues no new review until an allowed actor requests one,
   even with `reapprove = true`.
4. If ChatOps is enabled, test a new approve command from two users with
   the required role on an unapproved PR. Try the unlisted user first.
   Only the listed user should trigger a review. Confirm that an unlisted
   user's unapprove command leaves it in place and a listed user's
   unapprove command dismisses it.
5. Stop on any unexpected review or dismissal. Otherwise apply the tested
   policy to the intended repositories and check the next request.

Before rolling back to an older version, restore independent review
requirements or disable the affected approval paths. Allow the policy
cache to expire and verify the restriction before replacing replicas.
Review existing approvals separately. Changing the policy leaves them in place.

## Check the process

Set the public origin, then check liveness and readiness separately:

```bash
BASE_URL=https://stampbot.example.com
curl -fsS "${BASE_URL}/health"
curl -fsS "${BASE_URL}/ready"
```

- `/health` proves that the HTTP process answers.
- `/ready` proves that credentials are complete or first-run setup is available.

A production instance should report `configured: true` and
`setup_enabled: false`. An unconfigured instance with setup disabled returns
`503` from `/ready`.

For Kubernetes, inspect the Deployment without printing Secret data:

```bash
kubectl rollout status deployment/stampbot --namespace stampbot
kubectl get pods --namespace stampbot
kubectl logs deployment/stampbot --namespace stampbot --tail=100
kubectl get secret stampbot-github --namespace stampbot
```

The last command confirms that the Secret object exists. It does not prove that
all three required keys contain usable values.

## Follow one GitHub delivery

Open the GitHub App's **Advanced** settings, then open **Recent Deliveries**.
Record the delivery ID, event, action, response status, and a redacted response
body. Stampbot logs the same ID as `delivery_id` and records it on the trace as
`github.delivery_id`, so one delivery can be followed from GitHub to Loki and
Tempo.

| Response | Meaning | Next check |
| --- | --- | --- |
| `200`, `success` or `ok` | Stampbot completed the handler. | Read the pull request timeline. |
| `200`, `ignored` | The event was valid but did not require an action. | Check the action, labels, command, filters, and `reapprove`. |
| `200`, `error` | Policy, payload fields, or a GitHub operation failed. | Read the response message and matching logs. |
| `400` | The event header is missing, the request is malformed, the body is not JSON, or the connection dropped. | Redeliver the unchanged event. |
| `401` | The signature is missing or invalid. | Compare the App webhook secret with the runtime Secret. |
| `408` | The body didn't arrive within 10 seconds. | Check the network path and whether `stampbot_errors_total{error_type="body_read_timeout"}` is rising. Then redeliver the event. |
| `413` | The body exceeds 1 MiB, by its `Content-Length` or by the bytes read. | Save only the delivery metadata and report a reproducible case. |
| `503`, `Stampbot not configured` | One or more App credentials are missing. | Check App ID, private key, and webhook secret. |
| `503`, `Too many uploads in progress` | The bodies the replica was receiving already held 128 MiB. | Look for clients that stall their uploads: check connection counts at the ingress and `stampbot_errors_total{error_type="body_buffer_full"}`. Then redeliver the event. |
| `500`, `dismiss_failed` | Stampbot could not list reviews or dismiss every active approval. | Check the pull request timeline and matching logs. |
| Other `500` | The handler raised unexpectedly. | Find the sanitized exception for the delivery window. |

Stampbot does not schedule a retry, and GitHub doesn't redeliver a failed
webhook by itself. Before manually redelivering a failed
dismissal, confirm that the request still applies. Redelivery acts on all
currently active Stampbot approvals, including newer ones. After redelivery,
check that the intended approvals are dismissed on the pull request timeline.

## Check credentials and setup

Stampbot needs all three values:

- `STAMPBOT_APP_ID`;
- `STAMPBOT_PRIVATE_KEY`; and
- `STAMPBOT_WEBHOOK_SECRET`.

A private-key value may contain PEM text or select a regular file. A selected
file must be no larger than 64 KiB and must contain a complete private-key PEM
envelope.

First-run setup also needs both values below:

```dotenv
STAMPBOT_SETUP_ENABLED=true
STAMPBOT_BASE_URL=https://stampbot.example.com
```

The base URL is trusted configuration. Request host and forwarding headers do
not change the manifest callback or webhook URL.

Check setup only during the provisioning window:

```bash
curl -fsS "${BASE_URL}/setup/status"
```

The response contains only `configured` and `setup_enabled`. Setup closes after
credentials appear. Keep `STAMPBOT_SETUP_ENABLED=false` and
`STAMPBOT_SETUP_ALLOW_CONFIGURED=false` during normal operation.

For deliberate reprovisioning, set both flags to `true` for the shortest useful
window. Confirm `STAMPBOT_BASE_URL` first, store the replacement credentials,
then disable both flags.

## Check GitHub App access

Use the [permission table](service-settings.md#github-app-permissions) as the
source of truth.

| Symptom | Check |
| --- | --- |
| Approval lookup, creation, or dismissal fails | Pull requests has read and write access. |
| Repository policy is missing | Contents has read access and the App is installed on the repository. |
| Organization fallback is missing | The App is installed on the organization's `.github` repository. |
| Stampbot comments that it can't find a team | The team slug is spelled correctly, and Members has read access. GitHub reports both problems the same way. |
| Stampbot comments that GitHub doesn't support teams on personal accounts | The repository belongs to a user. Replace team entries with logins. |
| Policy fails with `Stampbot only looks up teams in the repository owner's organization` | An `allowed_authors`, `allowed_teams` or `allowed_approvers` entry names another organization. The error names the file and the corrected entry. |
| An authorized ChatOps user is rejected | Check Administration read access for the role check and Members read access for team lookup. Confirm the commenter matches any effective `allowed_approvers` restriction. |
| Comments never arrive | Issue comment and review comment events are subscribed. |

Approve changed App permissions on each installation before redelivering the
event.

## Inspect repository policy

Use Bash and an authenticated GitHub CLI with read access to the relevant
repositories. Set the repository coordinates.

```bash
OWNER=example-org
REPOSITORY=example-repo
```

Check the file revision in each location. For personal accounts, skip the
second command. A successful lookup prints the file's Git object ID.

```bash
gh api "repos/${OWNER}/${REPOSITORY}/contents/stampbot.toml" --jq .sha
gh api "repos/${OWNER}/.github/contents/stampbot.toml" --jq .sha
```

The repository file wins. Stampbot checks the organization file only when the
repository file is absent and the owner is an organization.

Check access before treating a `404` as an absent file. If neither file
exists, inspect the [service defaults](service-settings.md#service-wide-policy-defaults).
Otherwise, save the applicable file in a private temporary directory.
At the prompt enter `.github` for an organization policy or press Enter
for the repository's own file.

```bash
read -r -p "Repository containing the policy [${REPOSITORY}]: " SOURCE_REPO
SOURCE_REPO=${SOURCE_REPO:-${REPOSITORY}}
POLICY_DIR=$(mktemp -d) && POLICY_FILE="${POLICY_DIR}/stampbot.toml" &&
  gh api -H 'Accept: application/vnd.github.raw+json' \
    "repos/${OWNER}/${SOURCE_REPO}/contents/stampbot.toml" > "${POLICY_FILE}"
```

Stop if the download fails. An empty file would test the defaults instead.
From the target Stampbot source checkout with its
[development environment](../README.md#try-it-from-source) installed,
run this check in the same shell. It validates the file and the team owner.
It doesn't query GitHub for team membership.

```bash
.venv/bin/python - "${POLICY_FILE}" "${OWNER}" <<'PY'
from pathlib import Path
import sys

from stampbot.config import RepoConfig

config = RepoConfig.from_toml(Path(sys.argv[1]).read_text())
if not config.author_filter_from_defaults:
    config.author_filter_source = sys.argv[1]
if not config.approver_filter_from_defaults:
    config.approver_filter_source = sys.argv[1]
config.check_team_owner(sys.argv[2])
for setting in config.deprecated_settings:
    print(f"{setting} is deprecated. Check the oldest rollback version before migrating.")
print("stampbot.toml is valid")
PY
```

A valid file prints `stampbot.toml is valid`. An invalid one ends with a
`ValueError` that describes the problem. The script fills unset keys from this
checkout's `settings.toml` defaults, which may differ from the deployed
service's defaults.

After checking the file, remove the temporary copy.

```bash
rm -- "${POLICY_FILE}" && rmdir -- "${POLICY_DIR}"
```

A missing policy file moves lookup to the next source. GitHub also returns a
repository-level `404` when `OWNER/.github` doesn't exist or the App installation
doesn't include it. Stampbot treats that optional repository as unavailable and
uses service defaults.

A failure reading the target repository's policy stops automation for that
event. Once GitHub makes the organization repository available to the App, a
failure reading its policy does too. A readable but invalid file also stops
automation. Stampbot records these failures as policy-load errors.

## Diagnose label approval

| Symptom | Check |
| --- | --- |
| A labeled pull request is not approved | A current label appears in `approval_labels`, and every configured filter category passes. |
| A pull request shows a dismissed Stampbot approval marked `Duplicate Stampbot approval` | Expected when GitHub delivered two events for one new head to different replicas at once. Normally one active approval remains; if two do, check `stampbot_pr_dismissals_total{trigger_type="duplicate",status="failure"}` and the replica logs. |
| An approval label is reported missing | Create that label or remove it from policy. |
| A policy edit has no effect | Wait `STAMPBOT_REPO_CONFIG_CACHE_SECONDS` (default 300) or restart the replicas. A corrected file replaces an invalid one immediately, because errors are never cached. |
| Removing one approval label dismisses the review | This is current behavior, even when another approval label remains. |
| A new commit is not approved | `reapprove` defaults to `false`. Add an approval label again or comment `@stampbot approve` to approve the new head. |
| A repeated event creates no review | An active Stampbot approval already covers the current head. |
| `synchronize` does nothing with `reapprove = true` | A prior App review and a configured approval label must both exist. A nonempty `allowed_approvers` list requires a fresh request instead. |
| The label is present but no approval appears | Check who applied the approval label against [allowed approvers](repository-policy.md#allowed-approvers). Apply required labels first, then have an allowed actor add the approval label. |
| Title evaluation fails safely | Simplify the expression or split it. Each pattern has a 10 ms budget. |

Title matching accepts at most 20 patterns of 256 characters. It evaluates at
most 256 title characters. A timeout or engine error never creates an approval.

## Diagnose ChatOps

| Symptom | Check |
| --- | --- |
| `@stampbot help` does nothing | Put the command alone on the first line of a new pull request comment. Check that its webhook reached Stampbot. Each replica skips help it already posted on this pull request in the last hour, and all help once an installation has had 60 help comments in an hour. Check `stampbot_comments_suppressed_total`. |
| Approve or unapprove is forbidden | Check the commenter's `chatops_required_permission` and their login or team membership against `allowed_approvers`. |
| The command is unknown | Its word appears in `approve_commands` or `unapprove_commands`. |
| A custom command is ignored | Use one word containing only letters, digits and underscores. |
| A long comment is ignored | Retry below 65,536 characters. |
| ChatOps ignores label filters | Commands check the sender's role and approver eligibility independently of PR filters. |

`@stampbot help` does not require the collaborator permission check. It reports
the effective command and policy names so contributors can discover them.

## Inspect metrics privately

The public HTTP listener does not serve metrics. A request to its `/metrics`
path returns `404`.

For a source process, enable the separate loopback listener:

```bash
export STAMPBOT_METRICS_ENABLED=true
export STAMPBOT_METRICS_HOST=127.0.0.1
export STAMPBOT_METRICS_PORT=9090
.venv/bin/python -m stampbot
```

Query it from the same host:

```bash
curl -fsS http://127.0.0.1:9090/metrics
```

For Helm, set `metrics.enabled=true`. The chart creates a separate ClusterIP
Service that the Ingress never selects. Start a port-forward and leave it
running:

```bash
kubectl port-forward service/stampbot-metrics 9090:9090 --namespace stampbot
```

From another terminal:

```bash
curl -fsS http://127.0.0.1:9090/metrics
```

| Metric | Question |
| --- | --- |
| `stampbot_http_requests_total` | Which route templates and statuses are active? |
| `stampbot_webhook_signature_validations_total` | Are signature checks failing? |
| `stampbot_webhook_events_total` | Which authenticated events reach the handler? |
| `stampbot_repo_config_loads_total` | Is policy found, defaulted, cached, or invalid? |
| `stampbot_pr_approvals_total` | Are approval attempts succeeding? |
| `stampbot_pr_dismissals_total` | Are dismissals succeeding? |
| `stampbot_chatops_commands_total` | Are commands accepted, forbidden, throttled, or ignored? |
| `stampbot_comments_suppressed_total` | Is someone making Stampbot post too many comments? |
| `stampbot_github_api_requests_total` | Which GitHub operation fails? |
| `stampbot_github_api_rate_limit_remaining` | Is an installation near its API limit? |
| `stampbot_errors_total` | Which application error class is rising? |

The metrics listener has no application authentication. Bind it to loopback or
a private monitoring network.

## Check telemetry transport

OTLP uses TLS by default. For a collector with a private certificate authority,
set `OTEL_EXPORTER_OTLP_CERTIFICATE` to a mounted PEM CA path. The Helm chart can
mount that path from an existing Secret.

Use `STAMPBOT_OTEL_INSECURE=true` only for a plaintext collector on an isolated
development network. An HTTPS endpoint remains secure even when that flag is
set.

## Check Kubernetes policy

The chart leaves NetworkPolicy disabled because peer labels differ by cluster.
Before enabling it, compare its namespace and pod selectors with the labels in
your ingress controller, Prometheus, DNS, and OTLP collector.

The defaults allow HTTP from Stampbot and ingress-nginx peers, metrics from
Prometheus, DNS, TCP 443, and a labeled local collector. Kubernetes
NetworkPolicy cannot restrict TCP 443 by DNS name. Use a CNI or egress gateway
with hostname policy when destination control is required.

The default rules target the named `metrics` container port, so changing
`metrics.port` preserves them. Replace the raw rules only when peer selectors
or additional traffic differ from the defaults. The chart also disables
Kubernetes API token mounts and limits `/tmp` to 64 MiB by default.

## Respond to GitHub API failures

GitHub calls use a 30-second timeout. Stampbot retries server errors with
exponential backoff; authorization and rate-limit failures need operator action.

Each replica reuses one installation token until GitHub is about to expire it,
and reads the remaining limit from response headers. In steady state
`stampbot_github_api_requests_total{operation="get_token"}` rises about once per
hour per active installation. A faster rise points at restarts, new
installations, or token failures rather than event volume.

When the remaining limit is low:

1. Stop webhook redelivery loops.
2. Find repeated operations in logs and `stampbot_github_api_requests_total`.
3. Reduce avoidable event volume.
4. Wait for the installation limit to reset.

Adding replicas does not increase a GitHub App installation's rate limit.

## Roll back

For Helm:

```bash
helm history stampbot --namespace stampbot
helm rollback stampbot PREVIOUS_REVISION --namespace stampbot --wait
kubectl rollout status deployment/stampbot --namespace stampbot
helm test stampbot --namespace stampbot --logs --timeout 2m
```

For Cloud Run:

```bash
gcloud run revisions list --service stampbot --region us-central1
gcloud run services update-traffic stampbot \
  --region us-central1 \
  --to-revisions PREVIOUS_REVISION=100
```

A deployment rollback does not restore GitHub App settings, Kubernetes Secrets,
Secret Manager versions, or repository policy. Restore those separately when
they caused the incident.

## Escalate with safe evidence

Include:

- deployment mode and reported Stampbot version;
- image digest and chart version, when applicable;
- GitHub App permission and event-subscription state;
- delivery ID, event, action, status, and redacted response;
- a sanitized effective policy;
- logs around the delivery; and
- related error, policy, GitHub API, webhook, and rate-limit metrics.

Remove tokens, private keys, webhook secrets, cloud account identifiers,
customer data, and private repository content before sharing evidence.

Stampbot replaces GitHub tokens with `[REDACTED]` in every log line, including
lines from its libraries and, when it runs as `python -m stampbot`, from Uvicorn.
It doesn't recognize any other secret. Review `DEBUG`
output with extra care: PyGithub logs the full body of each GitHub response at
that level, which can include private repository content.
