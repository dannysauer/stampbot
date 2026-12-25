# Stampbot documentation

Start with what you need to do. The pages below keep setup instructions,
operational procedures, reference facts, and design discussion separate.

## Install and deploy

| You need to… | Read |
| --- | --- |
| Create the GitHub App or choose a runtime | [Install Stampbot](../INSTALLATION.md) |
| Move from Stampbot 1.12.7 to 2.x | [Keep author restrictions during the rollout](operations.md#upgrade-from-stampbot-1127) |
| Move from Stampbot 2.x to 3.x | [Update commands, policy and webhook handling](operations.md#upgrade-from-stampbot-2x-to-3x) |
| Limit who can request a review in Stampbot 3.1 or later | [Enable and verify allowed approvers](operations.md#enable-allowed_approvers-on-stampbot-31-or-later) |
| Install, upgrade, or roll back on Kubernetes | [Helm chart guide](../charts/stampbot/README.md) |
| Deploy through GitHub Actions to Google Cloud Run | [Deploy to Cloud Run](deploy-gcp-cloudrun.md) |
| Check signatures and provenance before promotion | [Verify a release](release-verification.md) |

## Configure and operate

| You need to… | Read |
| --- | --- |
| Write a repository's approval policy (`stampbot.toml`) | [Repository policy reference](repository-policy.md) |
| Set service options, credentials, or policy defaults | [Service settings reference](service-settings.md) |
| Look up routes, events, commands, metrics, or artifacts | [Interface reference](reference.md) |
| Diagnose a webhook, review, credential, or deployment failure | [Operations runbook](operations.md) |
| Record a scanner finding that doesn't affect Stampbot | [Record a VEX statement](vex.md) |
| Review what the scheduled scan proposes, or give it an API key | [Review the scan's proposals](vex.md#review-what-the-scheduled-scan-proposes) |

## Understand the design

| You want to know… | Read |
| --- | --- |
| How a pull request affects the next release | [Preview a release](release-preview.md) |
| How a signed webhook becomes a GitHub review | [Architecture](architecture.md) |
| Which trust and failure properties changes must preserve | [Security requirements](security-requirements.md) |

The repository also vendors the
[Google Python Style Guide](external/google-python-style-guide.md). Automation
keeps that external reference current; it isn't part of the Stampbot product
guide.

Contribution, governance, roadmap, and vulnerability-reporting policies remain
at the [repository root](../README.md#find-the-rest).
