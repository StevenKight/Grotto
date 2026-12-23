"""
security.py

Helpers for opaque (non-JWT) secret tokens: refresh tokens.

They are random, high-entropy strings handed to the client once and never
stored in plain text. Only their SHA-256 digest is kept, so a database leak
can't be replayed against the API. Lookups go by the digest.

Example:
    from app.utils.security import generate_token, hash_token

    token = generate_token()              # give this to the client
    digest = hash_token(token)            # store this in the database
"""

import hashlib
import secrets

# 32 bytes of entropy, URL-safe so the token can live in a cookie or a link.
TOKEN_BYTES = 32


def generate_token() -> str:
    """
    Generate a new URL-safe secret token.

    Returns:
        A random URL-safe string with TOKEN_BYTES of entropy.
    """
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    """
    Hash a secret token for storage.

    Args:
        token: The plain text token handed to the client.

    Returns:
        Hex-encoded SHA-256 digest of the token.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
