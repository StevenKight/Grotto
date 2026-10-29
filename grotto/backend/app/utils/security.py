"""
security.py

Helpers for opaque (non-JWT) secret tokens: refresh tokens and password
reset tokens.

Both kinds of token are random, high-entropy strings handed to the client
once and never stored in plain text. Only their SHA-256 digest is kept, so a
database leak can't be replayed against the API. Lookups hash the presented
token and compare digests in constant time.

Example:
    from app.utils.security import generate_token, hash_token, tokens_match

    token = generate_token()              # give this to the client
    digest = hash_token(token)            # store this in the database

    if tokens_match(presented, digest):
        ...
"""

import hashlib
import hmac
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


def tokens_match(token: str, digest: str) -> bool:
    """
    Check a presented token against a stored digest in constant time.

    Args:
        token: The plain text token presented by the client.
        digest: The stored hex digest to compare against.

    Returns:
        True if the token hashes to the stored digest, False otherwise.
    """
    return hmac.compare_digest(hash_token(token), digest)
