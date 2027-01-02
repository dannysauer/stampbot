# vex-triage

The scheduled security scan runs this tool on Trivy's report. It asks Claude
whether each new high or critical finding affects Stampbot, then writes the
answer as a proposed OpenVEX statement or the text of an issue. The workflow
opens the pull request and the issues. [docs/vex.md](../../docs/vex.md) explains
how to review them.

Run the tests from this directory. They don't call the Claude API:

```bash
uv run --locked pytest
uv run --locked mypy
```

To check `.openvex.json` after a manual edit, run this from the repository root.
It exits with status 0 and prints no problems when the document is valid:

```bash
uv run --locked --project tools/vex-triage vex-triage validate .openvex.json
```
