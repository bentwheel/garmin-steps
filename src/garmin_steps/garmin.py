"""Thin wrapper over python-garminconnect 0.3.x: token-only sessions, interactive login, 429 backoff.

garminconnect is imported lazily so `report` never pays for (or depends on) it.
"""

from __future__ import annotations

import getpass
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

AUTH_EXPIRED_MSG = "Garmin auth expired — run `garmin-steps login`"

# File name garminconnect 0.3.x writes inside the tokenstore directory
# (garminconnect/client/tokens.py: token_file_path()).
TOKEN_FILENAME = "garmin_tokens.json"

# Waits before retrying a call that got HTTP 429. Two retries, then give up:
# a cron job that runs again tomorrow is better than a retry storm.
BACKOFF_DELAYS = (30, 120)

# Library-level retries for 5xx/network errors only (it never retries 401/429).
LIB_RETRY_ATTEMPTS = 2


class AuthExpired(Exception):
    pass


class RateLimited(Exception):
    pass


def token_file(tokens_dir: Path) -> Path:
    return tokens_dir / TOKEN_FILENAME


def secure_tokens(tokens_dir: Path) -> None:
    """Enforce 0700 on the tokens dir and 0600 on the token file."""
    os.chmod(tokens_dir, 0o700)
    path = token_file(tokens_dir)
    if path.exists():
        os.chmod(path, 0o600)


def open_session(tokens_dir: Path) -> Any:
    """Return a logged-in Garmin client using saved tokens only (never credentials)."""
    from garminconnect import (
        Garmin,
        GarminConnectAuthenticationError,
        GarminConnectTooManyRequestsError,
    )

    if not token_file(tokens_dir).is_file():
        raise AuthExpired(f"no saved tokens in {tokens_dir}")
    # No email/password: if the tokens are rejected, login() raises instead of
    # falling back to a credential login.
    client = Garmin(retry_attempts=LIB_RETRY_ATTEMPTS)
    try:
        client.login(str(tokens_dir))
    except (GarminConnectAuthenticationError, FileNotFoundError) as e:
        raise AuthExpired(str(e)) from e
    except GarminConnectTooManyRequestsError as e:
        raise RateLimited(str(e)) from e
    return client


def call_with_backoff(
    fn: Callable[..., Any],
    *args: Any,
    delays: tuple[float, ...] = BACKOFF_DELAYS,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Call fn, retrying only on HTTP 429 with fixed, bounded waits.

    Auth failures surface as AuthExpired; a 429 that outlasts the retries as RateLimited.
    """
    from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError

    for delay in (*delays, None):
        try:
            return fn(*args)
        except GarminConnectAuthenticationError as e:
            raise AuthExpired(str(e)) from e
        except GarminConnectTooManyRequestsError as e:
            if delay is None:
                raise RateLimited(str(e)) from e
            print(f"Garmin rate limit (429); waiting {delay:g}s before one more try", file=sys.stderr)
            sleep(delay)


def interactive_login(
    tokens_dir: Path,
    force: bool = False,
    prompt: Callable[[str], str] = input,
    prompt_secret: Callable[[str], str] = getpass.getpass,
) -> str:
    """Log in with email/password(/MFA) and save tokens. Returns a status message.

    The password only lives in memory for the duration of the login call.
    """
    from garminconnect import Garmin

    tokens_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = token_file(tokens_dir)

    if path.exists() and not force:
        try:
            client = open_session(tokens_dir)
            return (
                f"Already logged in as {client.get_full_name() or 'unknown user'}; "
                "use `garmin-steps login --force` to log in again."
            )
        except AuthExpired:
            pass  # saved tokens are dead; fall through to a fresh login
    if path.exists():
        path.unlink()

    email = prompt("Garmin email: ").strip()
    password = prompt_secret("Garmin password: ")
    if not email or not password:
        raise AuthExpired("email and password are required")
    client = Garmin(
        email,
        password,
        prompt_mfa=lambda: prompt("MFA code: ").strip(),
        retry_attempts=LIB_RETRY_ATTEMPTS,
    )
    del password
    client.login(str(tokens_dir))  # writes garmin_tokens.json on success

    if not path.is_file():
        raise AuthExpired(f"login succeeded but no token file was written to {tokens_dir}")
    secure_tokens(tokens_dir)
    return f"Logged in as {client.get_full_name() or 'unknown user'}; tokens saved to {path}"
