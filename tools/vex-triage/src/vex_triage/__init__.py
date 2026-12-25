"""Triage for the vulnerabilities Stampbot's scheduled image scan reports."""


class TriageError(ValueError):
    """A scan report or VEX document that can't be used as is."""
