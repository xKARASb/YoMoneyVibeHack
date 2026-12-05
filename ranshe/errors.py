"""Failures of the precheck path. The command prints these and exits non-zero."""


class PrecheckError(Exception):
    """The path stopped before the wrong client could be contacted."""
