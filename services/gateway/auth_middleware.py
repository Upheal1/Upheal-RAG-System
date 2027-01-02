"""
Auth middleware for JWT validation using Supabase.
"""

from __future__ import annotations

import os
import uuid
from typing import Optional

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError
from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel

from services.shared.logging import get_logger


class AuthenticatedUser(BaseModel):
    """Represents an authenticated user from JWT token."""

    user_id: str
    email: Optional[str] = None
    exp: Optional[int] = None


_JWT_SECRET_ENV = "SUPABASE_JWT_SECRET"
_ALLOW_UNVERIFIED_JWT_ENV = "ALLOW_UNVERIFIED_JWT"
_JWKS_CLIENTS: dict[str, PyJWKClient] = {}
_logger = get_logger(__name__)


def _get_jwt_secret() -> Optional[str]:
    """
    Get the shared HS256 secret, or None if it is missing or unsafe to use.

    A UUID here is a Supabase signing *key ID* (`kid`), not a secret. Key IDs are
    public (they are in every token header and in the JWKS document), so accepting
    one as an HMAC secret would let anyone forge tokens for any user.
    """
    secret = os.getenv(_JWT_SECRET_ENV)
    if secret and is_key_id(secret):
        _logger.error("auth.jwt_secret_is_key_id - HS256 verification disabled")
        return None
    return secret


def is_key_id(value: str) -> bool:
    """Return whether *value* is a UUID, i.e. a public key ID and not a secret."""
    try:
        uuid.UUID(value.strip())
        return True
    except ValueError:
        return False


def _allow_unverified_jwt() -> bool:
    """Return whether unsigned JWT decoding is explicitly allowed for local dev."""
    return os.getenv(_ALLOW_UNVERIFIED_JWT_ENV, "").lower() in {"1", "true", "yes"}


def _get_jwks_urls() -> list[str]:
    """Build the list of Supabase JWKS URLs to try for ES256 verification."""
    supabase_url = os.getenv(
        "UPHEAL_SUPABASE_URL",
        "https://gcxxmjptbyvlabqzcprv.supabase.co",
    ).rstrip("/")
    return [
        f"{supabase_url}/.well-known/jwks.json",
        f"{supabase_url}/auth/v1/.well-known/jwks.json",
    ]


def _get_jwks_client(jwks_url: str) -> PyJWKClient:
    """Return a cached PyJWT JWKS client for Supabase signing key lookup."""
    if jwks_url not in _JWKS_CLIENTS:
        _JWKS_CLIENTS[jwks_url] = PyJWKClient(jwks_url)
    return _JWKS_CLIENTS[jwks_url]


def _try_es256_signing_key(token: str) -> Optional[object]:
    """Try to resolve the ES256 signing key from all JWKS URLs."""
    for url in _get_jwks_urls():
        try:
            client = _get_jwks_client(url)
            key = client.get_signing_key_from_jwt(token).key
            _logger.info(f"auth.es256_key_resolved - url={url}")
            return key
        except PyJWKClientError:
            _logger.warning(f"auth.es256_jwks_miss - url={url}")
            continue
        except Exception as exc:
            _logger.warning(f"auth.es256_jwks_error - url={url} error={exc}")
            continue
    return None


def _decode_token(token: str) -> dict:
    """Decode and validate JWT token using verified methods first.

    Tier 1: HS256 with SUPABASE_JWT_SECRET for shared-secret tokens.
    Tier 2: ES256 via JWKS for ECDSA tokens.
    Tier 3: optional unverified decode, enabled only for local development.
    """

    errors: list[str] = []

    # Tier 1: HS256 with shared secret
    secret = _get_jwt_secret()
    if secret:
        try:
            payload = jwt.decode(
                token,
                secret,
                algorithms=["HS256"],
                options={"verify_aud": False},
            )
            _logger.info("auth.token_decoded - tier=HS256")
            return payload
        except jwt.ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has expired",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except jwt.InvalidTokenError as e:
            errors.append(f"HS256: {e}")
            _logger.debug(f"auth.hs256_failed - error={e}")

    # Tier 2: ES256 via JWKS
    try:
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg", "HS256")
    except Exception:
        algorithm = "unknown"

    if algorithm == "ES256":
        signing_key = _try_es256_signing_key(token)
        if signing_key is not None:
            try:
                payload = jwt.decode(
                    token,
                    signing_key,
                    algorithms=["ES256"],
                    options={"verify_aud": False},
                )
                _logger.info("auth.token_decoded - tier=ES256")
                return payload
            except jwt.ExpiredSignatureError:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has expired",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            except jwt.InvalidTokenError as e:
                errors.append(f"ES256: {e}")
                _logger.warning(f"auth.es256_decode_failed - error={e}")

    # Tier 3: Unverified decode, explicitly enabled for local development only.
    if _allow_unverified_jwt():
        _logger.warning(
            "auth.unverified_decode - all_tiers_failed, using unverified decode "
            "(explicitly enabled for dev only)"
        )
        try:
            payload = jwt.decode(
                token,
                options={"verify_signature": False, "verify_aud": False},
                algorithms=["HS256", "ES256"],
            )
            return payload
        except Exception as e:
            _logger.error(f"auth.decode_failed - errors={errors}, unverified_error={e}")

    _logger.error(f"auth.decode_failed - errors={errors}")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=f"Invalid token: {'; '.join(errors) if errors else 'no verified decoding method succeeded'}",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    request: Request,
) -> AuthenticatedUser:
    """
    FastAPI dependency to extract and validate user from JWT token.

    Expects Authorization header in format: "Bearer <token>"

    Returns AuthenticatedUser with user_id from token's 'sub' claim.
    """
    authorization = request.headers.get("Authorization")
    
    if not authorization:
        logger = get_logger(__name__)
        logger.warning("auth.missing_header")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header format. Expected: 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = parts[1]
    payload = _decode_token(token)

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing 'sub' claim",
            headers={"WWW-Authenticate": "Bearer"},
        )

    email = payload.get("email")

    user = AuthenticatedUser(
        user_id=user_id,
        email=email,
        exp=payload.get("exp"),
    )
    request.state.user = user  # read by the per-user rate limiter
    return user


def require_auth(
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """
    Explicit dependency for endpoints requiring authentication.
    """
    return user
