# Preview a release before merging

Open the **Release preview** workflow run for a pull request to `main` and read
the summary. It refreshes when the PR opens, reopens, receives commits, changes
title or description, or becomes ready for review. It has read-only access and
publishes no artifacts.

## Read the forecast

Both rows include unreleased commits on the target branch. They use the same
[application planner](../.github/scripts/release_plan.py) that runs after merge.

- **Squash** uses the pull request title as the subject and assumes the
  individual commit bodies keep their `BREAKING CHANGE:` lines. A `!` in an
  individual commit subject loses its meaning when it becomes a bullet in the
  squash message. Check the final message before merging.
- **Rebase** keeps each commit subject and body. Use this row for a
  fast-forward that preserves those messages too.

A `fix:` subject requests a patch and a `feat:` subject requests a minor
release. Once a fix or feature triggers a release, a breaking marker anywhere
in the release range requests a major release. For example, squashing a
`feat!:` commit under a `fix:` title without a breaking footer can change a
major bump to a patch. A marker only in the PR description has no effect.

Every app release requests chart publication. Chart changes since the last
chart tag can also request publication on their own. The chart publisher
calculates the chart version separately.

## Review compatibility

The summary flags edits to policy, settings, webhook handling, permissions,
telemetry, the Helm chart and interface documentation. These are prompts for
review. Check whether an existing configuration, automation or deployment
would need changes. If so, document the migration and preserve the breaking
marker in the commit that will reach `main`.

The preview uses the merged tree and tags available at checkout. New pushes
and releases can change it. Update the branch if the latest tag is outside
the PR base history. The post-merge release workflow makes the final decision.
