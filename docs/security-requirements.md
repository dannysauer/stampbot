# Security requirements

Use these requirements when changing Stampbot. They describe properties the
implementation and deployment must preserve. They do not replace a threat
model or a review of the environment where Stampbot runs.

## Authenticate before parsing

- Verify `X-Hub-Signature-256` against the raw webhook body.
- Compare signatures in constant time.
- Reject a missing or invalid signature before parsing JSON.
- Keep the declared and actual body limit at 1 MiB or lower.
- Enforce the actual body limit while reading the request, not after. A chunked
  request carries no `Content-Length`, so a body buffered before it is measured
  costs memory an unauthenticated client controls.
- Accumulate the body in one contiguous buffer. The client also chooses the
  chunk size, and a list of chunks pays a separate object header and pointer
  per chunk, so an upload paced in tiny chunks would cost many times its length.
- Bound how long each body may take, and how much memory all of them may hold
  together. A client that stops sending otherwise keeps its buffer for as long as
  it likes. Count bytes, not requests, or idle connections can use up the limit
  and block real deliveries.
- Refuse data past that bound instead of making it wait. The server buffers the
  first part of a waiting request's body, so a queue needs memory too.
- Never let that bound refuse a health probe. Uvicorn's `limit_concurrency`
  counts idle connections and answers `503` to everything past the limit, so
  that many silent clients could make Kubernetes restart the Pod.
- Bound what the server buffers around a body: the request line, headers, chunk
  extensions, trailers, and requests sent ahead of a response. The application
  can't see any of these arrive, and Uvicorn's default parser has no limit.
- Drop trailers. A field that arrives after the body must not pass for a header.
- Ignore everything that follows a `CONNECT` or an upgrade offer, and close the
  connection after the answer. Uvicorn's parser can take the rest of that
  request's body for a new request. A proxy that forwards `Upgrade` and reuses
  connections could then mix up its clients' requests.
- Measure what a parser costs before choosing it for its limits. Uvicorn's `h11`
  parser has a header limit, but it's written in Python. One client sending a
  body in one-byte chunks at 1.5 MB/s kept it busy enough to fail health probes.
- Treat every payload field as untrusted after signature verification.

A matching signature proves that the sender knew the webhook secret and that
the body has not changed since signing. When only GitHub and Stampbot's
operators and runtime hold that secret, Stampbot treats the request as a GitHub
delivery. Pull request titles, comments, labels, and repository policy remain
untrusted input.

## Limit approval authority

- Use GitHub App and installation credentials, never a personal access token.
- Request only the permissions in the
  [service settings reference](service-settings.md#github-app-permissions).
- Accept ChatOps commands only on a new comment whose first line contains
  the command alone, without indentation.
- Require the webhook sender and comment author to match by ID and login.
  Check the sender's repository permission before an approve or unapprove command.
- When `allowed_approvers` is nonempty, also require a listed login or verified
  team member for approval and dismissal commands. For label approvals, require
  that actor on the event adding the approval label. Never infer permission
  from a label already present. Keep label removal effective for revocation.
- Create and dismiss reviews only under Stampbot's App identity.
- Never merge pull requests or change branch protection.
- Keep `reapprove` an explicit repository choice.
- Limit comments that someone without repository access can cause, per pull
  request and per installation. Never apply that limit to a dismissal.

GitHub branch rules remain the final enforcement boundary.

## Fail closed on policy input

- Require every configured label-driven filter category to pass.
- Treat login and team entries in `allowed_authors` as alternatives within the
  author category.
- Reject teams outside the repository owner's organization in either list.
- Keep ChatOps authorization separate from label-driven filters.
- Stop automation for readable but invalid TOML.
- Stop automation when GitHub cannot complete a target-repository policy read.
- Stop automation when GitHub exposes a fallback repository but cannot complete
  its policy read.
- Cache only valid policy results, never a read failure or an invalid file.
- Bound cached policy age to `STAMPBOT_REPO_CONFIG_CACHE_SECONDS`. Never build
  one cached entry from another, which would add their ages together. A policy
  edit can lag by that long on each replica; set `0` where tightening must
  apply immediately.
- Reject unknown permission names and invalid command lists.
- Bound title length, pattern count, pattern length, and match time.
- Run title matching outside the asyncio event loop.
- Reject the event when matching times out or the regex engine fails.

Service defaults may apply after GitHub finds no applicable policy file. They
also apply when the optional `OWNER/.github` repository doesn't exist or isn't
part of the App installation. When GitHub shows that repository but answers `404`
for the file, Stampbot takes it to have no policy, because an empty repository
gives the same answer.

## Protect credentials and setup

- Keep private keys, webhook secrets, installation tokens, cloud credentials,
  and kubeconfigs out of source control, logs, examples, and issue reports.
- Use ignored local files for development and a managed secret store in
  production.
- Accept a private-key path only when it selects a regular file no larger than
  64 KiB with a complete private-key PEM envelope.
- Leave setup disabled by default.
- Build setup URLs only from the operator-configured trusted base URL.
- Close setup after all App credentials exist.
- Require a separate explicit flag to reopen setup on a configured instance.
- Prevent setup HTML from being cached, framed, or forwarded as a referrer.
- Never return the App ID from the setup status response.

The setup callback displays credentials once. Restrict access to every setup
route during that short provisioning window.

## Isolate operational interfaces

- Never register `/metrics` on the public HTTP listener.
- Keep the separate metrics listener disabled by default.
- Bind source deployments to loopback unless a private monitoring network is
  ready.
- Keep the Helm metrics Service separate from the main Service and Ingress.
- Treat metrics as sensitive because installation IDs and traffic patterns may
  appear in series.
- Use matched route templates or fixed fallback values for HTTP metric labels.
- Never put raw paths, repository names, pull request numbers, or comment text
  in labels.

The metrics listener has no application authentication. Network placement is
its access control.

## Secure telemetry transport

- Use TLS for OTLP by default.
- Permit plaintext only after an explicit literal boolean opt-in.
- Never let a plaintext flag downgrade an HTTPS endpoint.
- Mount a private CA from a Secret or equivalent secret store.
- Do not place certificate contents in Helm values or repository files.

Spans can contain repository, user, pull request, and installation context.

## Harden Kubernetes defaults

- Do not mount a service-account token unless a container needs the Kubernetes
  API.
- Keep the root filesystem read-only and bound writable temporary storage.
- Keep application code and dependencies owned by root in the image, so the app's
  user can't change them even where the root filesystem is writable.
- Drop Linux capabilities and block privilege escalation.
- Run as a non-root user with a runtime-default seccomp profile.
- Avoid blanket namespace and pod selectors in enabled NetworkPolicy rules.
- Limit ingress to expected application, ingress, and monitoring peers.
- Limit egress to DNS, HTTPS, required application peers, and the collector.

Kubernetes NetworkPolicy cannot restrict TCP 443 by hostname. Document that
residual risk and use a capable CNI or egress gateway when destinations must be
named.

## Keep the supply chain inspectable

- Follow the repository's pinning policy for Python packages, Actions, and
  container bases.
- Run Renovate's dependency resolution and export on a read-only runner
  without the automation App key or persisted checkout credentials. A fresh
  runner checks the artifact contains only the two expected nonempty regular
  files and stages them as data against the pushed revision. Only a changed
  export needs the App's repository contents write permission. Review both
  generated files in the pull request.
- Keep CodeQL, secret detection, fuzzing, dependency review, and container
  scanning active.
- If you suppress a finding, record why and set an expiry or follow-up.
- State which release signatures, checksums, attestations, and VEX documents
  actually exist.
- Ship only the dependencies `poetry.lock` resolves. `requirements.txt` is
  its export and the allowlist for the runtime image: a Lint step confirms
  the two match, the build removes the installers, and the `Image Contents`
  check compares the image's installed distributions with the file on every
  pull request. That check detects drift between the lockfile and the image;
  it does not defend against a compromised dependency, which is what
  `--require-hashes` and review of lockfile changes are for.
- Pin verified chart versions and image digests during controlled promotion.

Use [Verify a release](release-verification.md) for the current artifact and
provenance commands.

## Make failures useful and safe

- Name the failed operation without printing credential values.
- Return generic internal errors to webhook callers.
- Scrub GitHub tokens from every log record, including records from third-party
  loggers and exception text. Match the documented prefixes, not a fixed length:
  installation tokens grew from 40 characters to about 520 in 2026.
- Preserve enough structured context to correlate a failure with a delivery.
- Remove private repository, customer, account, and cloud identifier data before
  sharing evidence.

The [operations runbook](operations.md#escalate-with-safe-evidence) lists the
useful evidence and the required redactions.

## Verify security-sensitive changes

Run focused tests for the changed boundary and the full suite. Preserve 100%
statement and branch coverage unless the repository explicitly changes that
policy.

For chart changes, also run:

- Helm lint;
- Helm unit tests;
- schema-negative cases for mutually exclusive settings;
- kubeconform on each affected feature combination; and
- an install or upgrade test when runtime wiring changes.

For documentation changes, verify every command against the current source or a
rendered artifact. Never publish a security promise that the implementation
does not enforce.
