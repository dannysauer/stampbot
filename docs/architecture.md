# Architecture

Stampbot sits between GitHub's webhook service and pull request review API. It
keeps no database and owns no merge state.

Think of it as a reviewer with one job. It may raise its hand, withdraw that
hand, and explain a configuration error. The Merge button remains across the
table. That's as far as the metaphor goes.

## Request path

```mermaid
flowchart LR
    github["GitHub webhook"]
    http["POST /webhook"]
    signature["Verify HMAC"]
    route["Route event"]
    policy["Load policy"]
    decision{"Action allowed?"}
    installation["Reuse installation client"]
    write["Write review or comment"]
    signals["Logs, metrics, traces"]

    github --> http
    http --> signature
    signature --> route
    route --> policy
    policy --> decision
    decision -->|yes| installation
    installation --> write
    decision -->|no| signals
    route --> signals
    write --> signals
```

GitHub signs the raw request body with the App's webhook secret. The HTTP layer
checks that signature before parsing JSON or routing the event. It also rejects
bodies larger than 1 MiB, counting the bytes as they arrive so an oversize body
is refused before it is all in memory. Each body has 10 seconds to arrive, and
all the bodies being read may hold 128 MiB together, so clients that stall can't
fill a replica's memory with them. Stampbot doesn't limit how many connections
are open. Do that at the ingress.

A valid request moves to `WebhookHandler`. The handler loads policy for the
target repository and decides whether the event calls for approval, dismissal,
a help comment, or no action.

When a write is needed, `GitHubAppClient` builds a client for that operation
on credentials shared per installation. The first operation signs an App JWT and
exchanges it for an installation token; later operations reuse that token until
shortly before GitHub expires it. GitHub scopes the token to the installation.
The visible result lands on the pull request timeline; the webhook response only
describes what Stampbot did.

Pull request actions that cannot change review state, such as `edited`,
`closed`, and `review_requested`, return before any policy read or GitHub
request.

## Review state

Stampbot finds its state in GitHub reviews instead of local storage. Replicas
therefore agree without coordination, and GitHub remains authoritative.

```mermaid
stateDiagram-v2
    [*] --> Unapproved
    Unapproved --> Approved: eligible label request or authorized command
    Approved --> Dismissed: label removed or unapprove command
    Approved --> Stale: head commit changes
    Stale --> Approved: eligible renewal or fresh authorized request
    Dismissed --> Approved: later eligible request
```

The same flow in words:

- With an empty `allowed_approvers` list, `opened`, `reopened`, and
  `labeled` may create a label-driven approval.
  GitHub sends both `opened` and `labeled` for a pull request created with a
  label, so two replicas can approve at once. Stampbot accepts that and
  dismisses every approval of the head except the newest afterwards, rather
  than letting one event defer to another and risk a missed approval when the
  other never arrives.
- Every configured eligibility category must pass before that approval.
- Removing any configured approval label dismisses active Stampbot approvals.
- A new head makes an old approval stale. Without an approver restriction,
  `reapprove` decides whether a push can renew a previous approval.
- When `allowed_approvers` is set to a nonempty list, only the event adding
  the approval label identifies its sender. An allowed actor must add that
  label or post an authorized command for each new approval. The command
  also requires the configured repository role.
- An authorized ChatOps command may approve the current head or dismiss active
  Stampbot reviews.

This is only Stampbot's state machine. GitHub applies branch rules, dismissal
settings, and merge requirements after it.

## Policy boundary

For every event, Stampbot looks for policy in this order:

1. `stampbot.toml` on the target repository's default branch;
2. `stampbot.toml` in the owner's `.github` repository, for organization-owned
   repositories; and
3. defaults from the running service.

The first file wins. Repository and organization files are not merged. A
missing file moves lookup to the next source.

Each replica caches valid results for `STAMPBOT_REPO_CONFIG_CACHE_SECONDS`
(default 300). It remembers a repository's own policy, or that there is none,
per installation, repository, and default branch. It remembers the fallback
separately, per installation and owner. Most repositories in an organization
have no file of their own, so the first event from any of them pays for the
fallback and the rest reuse it.

If a repository's entry held a copy of the organization's policy, that copy could
start its own 300 seconds just before the original expired, and an edit could
take twice as long to apply. That's why the caches are separate. Invalid policy
and read failures bypass both caches, so the fail-closed paths below always
re-read GitHub.

The organization repository is optional. GitHub returns a repository-level
`404` when `OWNER/.github` doesn't exist or the App installation doesn't include
it; Stampbot continues to service defaults in either case. A failure reading
the target repository's policy stops automation for that event. Once GitHub
makes the organization repository available to the App, a failure reading its
policy does too. A readable but invalid file also stops automation. Operators
should alert on `stampbot_repo_config_loads_total{status="error"}`.

Repository title patterns cross a smaller boundary inside this flow. A
maintainer supplies the expression, while any pull request author may supply
the title. Stampbot bounds pattern count and length, caps title length, applies
a per-pattern timeout, and runs matching outside the event loop. A timeout
fails closed.

## Components

| Component | Owns |
| --- | --- |
| `stampbot/main.py` | HTTP routes, body limits, setup gates, and request metrics |
| `stampbot/http_protocol.py` | Limits on what one connection may send |
| `stampbot/webhook_handler.py` | Event routing, ChatOps and the review lifecycle |
| `stampbot/review_requests.py` | Webhook context, sender identity and label event decisions |
| `stampbot/chatops.py` | ChatOps comment parsing and the help text |
| `stampbot/comment_limiter.py` | Limits on comments that people without access can cause |
| `stampbot/repo_policy.py` | Policy lookup, per-replica caches and approver membership checks |
| `stampbot/github_client.py` | App authentication, installation clients, retries, and GitHub calls |
| `stampbot/github_operation.py` | Timing and counting shared by the calls an installation makes |
| `stampbot/github_contents.py` | Repository file reads, and what a `404` on one means |
| `stampbot/redaction.py` | The GitHub token pattern and its removal from text |
| `stampbot/installation_auth.py` | Installation credentials: one token exchange at a time per installation, traced and counted |
| `stampbot/config.py` | Service settings, repository defaults, TOML parsing, and policy validation |
| `stampbot/manifest.py` | Trusted setup URLs and GitHub App manifest creation |
| `stampbot/metrics.py` | Prometheus metric definitions and the dedicated listener lifecycle |
| `stampbot/telemetry.py` | Optional OpenTelemetry export and span helpers |
| `stampbot/version.py` | One runtime version shared by HTTP, metrics, and traces |
| `charts/stampbot/` | Kubernetes packaging and deployment policy |

The [interface reference](reference.md) describes the surfaces these components
expose. The [repository policy reference](repository-policy.md) and the
[service settings reference](service-settings.md) describe their inputs.

## Trust boundaries

Stampbot rejects a webhook body unless its HMAC-SHA256 signature passes a
constant-time comparison. A match proves that the sender knew the webhook
secret and that the body has not changed since signing. When only GitHub and
Stampbot's operators and runtime hold that secret, Stampbot treats the request
as a GitHub delivery. The payload remains untrusted data.

Repository policy has the trust level of the default branch that holds it.
Anyone who can change that file can change when Stampbot approves in that
repository.

The App private key and webhook secret are credentials. They belong in a secret
store, never in repository policy, logs, examples, or issue reports.
Installation tokens are short-lived and installation-scoped, but they still
carry the App permissions listed in the
[service settings reference](service-settings.md#github-app-permissions).

`/setup` returns generated credentials during the manifest flow. It is disabled
by default, uses only the configured trusted base URL, and closes automatically
after credentials are present. Reopening it requires a second explicit flag.
Metrics use a disabled-by-default listener on a separate port. That listener
has no application-level authentication, so bind it only to loopback or a
private monitoring network. The public HTTP listener never serves `/metrics`.

Endpoint labels use route templates, and unmatched paths collapse to one value.
Raw attacker-controlled paths never become labels.

## Deliberate limits

Stampbot creates and dismisses reviews made by its own App identity. It doesn't
merge, edit branch protection, grant repository access, or impersonate a native
`CODEOWNERS` entry.

Those limits keep its decision visible and leave final control with GitHub's
rules and the people who own the repository.
