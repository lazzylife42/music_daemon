# music_daemon/keychain.py
"""Secrets live in the system keychain (macOS Keychain, Windows Credential Locker, Secret
Service on Linux), never in a file. One item per secret, under the current user."""
import getpass

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

DISCOGS_TOKEN = "discogs-token"  # same item as `security add-generic-password -s discogs-token`


def get(service: str) -> str | None:
    try:
        return keyring.get_password(service, getpass.getuser()) or None
    except KeyringError as exc:
        raise RuntimeError(f"Keychain refused to read {service}: {exc}") from exc


def put(service: str, value: str) -> None:
    try:
        keyring.set_password(service, getpass.getuser(), value)
    except KeyringError as exc:
        raise RuntimeError(f"Keychain refused to store {service}: {exc}") from exc


def delete(service: str) -> None:
    try:
        keyring.delete_password(service, getpass.getuser())
    except PasswordDeleteError:
        pass  # nothing stored: already the wanted state
    except KeyringError as exc:
        raise RuntimeError(f"Keychain refused to delete {service}: {exc}") from exc
