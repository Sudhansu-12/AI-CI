"""Vault / KMS wrapper for tenant credentials.

NOTE: Python's standard library exposes a top-level ``secrets`` module. Inside
this package, always import the stdlib explicitly (``import secrets as
stdlib_secrets``) when randomness primitives are needed; this subpackage owns
the application's secret-store abstraction.
"""
