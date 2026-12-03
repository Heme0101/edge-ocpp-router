"""Charger and site-meter authentication: OCPP 1.6 Security Profile 1 (HTTP Basic auth).

Every charge point, and the site meter, connects with an HTTP Basic `Authorization`
header: the username is its charge point id (the last segment of the URL it connects
to), and the password is its own secret (the OCPP 1.6 security whitepaper's
AuthorizationKey, 16 to 40 characters). The server keeps only a salted scrypt hash of
each password, in a JSON file that must never be committed:

    {"version": 1, "chargers": {"CP_1": "scrypt$16384$8$1$<salt>$<hash>", ...}}

A connection is refused, before it reaches the controller, if the id is unknown, the
password is wrong, the header is missing, or the username is not the id in the URL. So
nothing can connect as the site meter and feed it false readings, or take over a real
charger's connection by connecting with its id.

Limit: without TLS (Security Profile 2) the password crosses the network in plain text,
so anyone who can watch the traffic can read it. Profile 1 stops everyone else.

Manage the file from the repository root (paths default to server.credentials_path in
config/site_config.json):

    python -m edge_router.auth add CP_7              # prints a new random password, once
    python -m edge_router.auth add CP_7 --prompt     # a password the charger already has
    python -m edge_router.auth add CP_7 --replace    # new password for an existing id
    python -m edge_router.auth remove CP_7
    python -m edge_router.auth list
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import getpass
import hashlib
import hmac
import json
import os
import secrets
import string
import sys
import tempfile
from pathlib import Path

FILE_VERSION = 1
PASSWORD_MIN_LEN = 16           # OCPP 1.6 security whitepaper: AuthorizationKey length
PASSWORD_MAX_LEN = 40
GENERATED_PASSWORD_LEN = 32
# scrypt cost: about 16 MiB and a few tens of ms per check, done off the event loop.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SALT_BYTES, HASH_BYTES = 16, 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
MAX_ID_LEN = 255
_PASSWORD_ALPHABET = string.ascii_letters + string.digits


class CredentialsError(ValueError):
    """The credentials file is missing, unreadable, or malformed."""


def check_charger_id(charger_id) -> str:
    """A charge point id usable as a Basic-auth username and a URL segment."""
    if not isinstance(charger_id, str) or not charger_id or charger_id != charger_id.strip():
        raise CredentialsError(f"invalid charger id {charger_id!r}: empty, or spaces at either end")
    if len(charger_id) > MAX_ID_LEN or not charger_id.isprintable() or any(c in charger_id for c in ":/"):
        raise CredentialsError(f"invalid charger id {charger_id!r}: use printable characters "
                               f"without ':' or '/', at most {MAX_ID_LEN}")
    return charger_id


def check_password(password) -> str:
    if not isinstance(password, str) or not PASSWORD_MIN_LEN <= len(password) <= PASSWORD_MAX_LEN:
        raise CredentialsError(f"a password must be {PASSWORD_MIN_LEN} to {PASSWORD_MAX_LEN} characters")
    if not all("!" <= c <= "~" for c in password):
        raise CredentialsError("a password may contain only printable ASCII characters, no spaces")
    return password


def generate_password(length: int = GENERATED_PASSWORD_LEN) -> str:
    """Letters and digits only: some chargers' setup screens reject symbols."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8", errors="surrogateescape"), salt=salt,
                          n=n, r=r, p=p, dklen=dklen, maxmem=_SCRYPT_MAXMEM)


def hash_password(password: str) -> str:
    check_password(password)
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, HASH_BYTES)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def _parse_hash(encoded):
    """-> (n, r, p, salt, digest). Raises CredentialsError if malformed."""
    try:
        scheme, n, r, p, salt, digest = encoded.split("$")
        n, r, p = int(n), int(r), int(p)
        salt = base64.b64decode(salt, validate=True)
        digest = base64.b64decode(digest, validate=True)
    except (AttributeError, ValueError, binascii.Error):
        raise CredentialsError("malformed password hash") from None
    if scheme != "scrypt" or n < 2 or n & (n - 1) or not 1 <= r <= 64 or not 1 <= p <= 16 \
            or 128 * n * r > _SCRYPT_MAXMEM // 2 or len(salt) < 8 or len(digest) < 16:
        raise CredentialsError("malformed password hash")
    return n, r, p, salt, digest


def verify_password(password, encoded: str) -> bool:
    """Constant-time comparison; False for a wrong password or a malformed hash."""
    if not isinstance(password, str):
        return False
    try:
        n, r, p, salt, digest = _parse_hash(encoded)
    except CredentialsError:
        return False
    return hmac.compare_digest(_scrypt(password, salt, n, r, p, len(digest)), digest)


def load_credentials(path) -> dict[str, str]:
    """-> {charger id: password hash}. Every entry is checked, so a damaged file stops the
    server at startup instead of silently locking chargers out."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CredentialsError(f"credentials file {path} not found") from None
    except OSError as error:
        raise CredentialsError(f"cannot read credentials file {path}: {error}") from None
    except ValueError as error:
        raise CredentialsError(f"credentials file {path} is not valid JSON: {error}") from None
    if not isinstance(data, dict) or set(data) != {"version", "chargers"}:
        raise CredentialsError(f"{path}: expected exactly the keys 'version' and 'chargers'")
    if data["version"] != FILE_VERSION or isinstance(data["version"], bool):
        raise CredentialsError(f"{path}: unsupported version {data['version']!r} (expected {FILE_VERSION})")
    if not isinstance(data["chargers"], dict):
        raise CredentialsError(f"{path}: 'chargers' must be an object of id -> password hash")
    for charger_id, encoded in data["chargers"].items():
        check_charger_id(charger_id)
        try:
            _parse_hash(encoded)
        except CredentialsError:
            raise CredentialsError(f"{path}: malformed password hash for {charger_id!r}") from None
    return dict(data["chargers"])


def _write_private_json(path, data: dict):
    """Write atomically (a reader never sees half a file), readable by the owner only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def save_credentials(path, hashes: dict[str, str]):
    _write_private_json(path, {"version": FILE_VERSION, "chargers": dict(sorted(hashes.items()))})


class Authenticator:
    """Checks a connecting charger's Basic-auth credentials against the stored hashes."""

    def __init__(self, hashes: dict[str, str]):
        for charger_id, encoded in hashes.items():
            check_charger_id(charger_id)
            _parse_hash(encoded)
        self._hashes = dict(hashes)
        # An unknown id is checked against this, so a refusal takes as long as for a known
        # id with a wrong password: response timing does not reveal which ids exist.
        self._dummy = hash_password(generate_password())

    @classmethod
    def from_file(cls, path) -> "Authenticator":
        return cls(load_credentials(path))

    def __contains__(self, charger_id) -> bool:
        return charger_id in self._hashes

    def __len__(self) -> int:
        return len(self._hashes)

    def check(self, charger_id: str, password: str) -> bool:
        encoded = self._hashes.get(charger_id)
        ok = verify_password(password, encoded if encoded is not None else self._dummy)
        return ok and encoded is not None

    async def check_async(self, charger_id: str, password: str) -> bool:
        """scrypt is deliberately slow: run it in a worker thread so the allocation loop
        is never held up by a connection attempt."""
        return await asyncio.to_thread(self.check, charger_id, password)


def load_password_file(path) -> dict[str, str]:
    """Plain-text {id: password}, for the simulators only. Never use one on a real site."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CredentialsError(f"cannot read password file {path}: {error}") from None
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise CredentialsError(f"{path}: expected an object of id -> password")
    return data


# ----------------------------------------------------------------------------- command line

def _default_credentials_path():
    from edge_router.config import ConfigError, load_site_config
    try:
        path = load_site_config().credentials_path
    except ConfigError as error:
        raise SystemExit(f"config error: {error}")
    if path is None:
        raise SystemExit("server.credentials_path is null in config/site_config.json; "
                         "pass --credentials PATH")
    return path


def _load_or_empty(path) -> dict[str, str]:
    return load_credentials(path) if Path(path).exists() else {}


def _cli_add(args, path):
    hashes = _load_or_empty(path)
    ids = [check_charger_id(charger_id) for charger_id in args.ids]
    if len(set(ids)) != len(ids):
        raise CredentialsError("the same id is listed twice")
    existing = [charger_id for charger_id in ids if charger_id in hashes]
    if existing and not args.replace:
        raise CredentialsError(f"already present: {', '.join(existing)} (use --replace to set a new password)")
    if args.prompt and len(ids) != 1:
        raise CredentialsError("--prompt sets one id at a time")
    passwords = {}
    for charger_id in ids:
        if args.prompt:
            password = getpass.getpass(f"password for {charger_id}: ")
            if getpass.getpass("again: ") != password:
                raise CredentialsError("the passwords do not match")
            passwords[charger_id] = check_password(password)
        else:
            passwords[charger_id] = generate_password()
    for charger_id, password in passwords.items():
        hashes[charger_id] = hash_password(password)
    save_credentials(path, hashes)
    if args.password_file:
        plain = load_password_file(args.password_file) if Path(args.password_file).exists() else {}
        plain.update(passwords)
        _write_private_json(args.password_file, plain)
    print(f"saved to {path}")
    if not args.prompt:
        print("Set each password in its charger (OCPP AuthorizationKey). It is not stored in "
              "readable form and will not be shown again:")
        for charger_id, password in passwords.items():
            print(f"  {charger_id}  {password}")
    if args.password_file:
        print(f"plain-text copy for the simulators: {args.password_file} (never use one on a real site)")


def _cli_remove(args, path):
    hashes = load_credentials(path)
    missing = [charger_id for charger_id in args.ids if charger_id not in hashes]
    if missing:
        raise CredentialsError(f"not present: {', '.join(missing)}")
    for charger_id in args.ids:
        del hashes[charger_id]
    save_credentials(path, hashes)
    print(f"removed {', '.join(args.ids)} from {path}. A charger that is connected now stays "
          f"connected until it reconnects: restart the server to drop it at once.")


def _cli_list(args, path):
    hashes = _load_or_empty(path)
    if not hashes:
        print(f"no credentials in {path}")
    for charger_id in sorted(hashes):
        print(charger_id)


def cli(argv=None):
    parser = argparse.ArgumentParser(prog="python -m edge_router.auth",
                                     description="Manage charger and site-meter passwords "
                                                 "(OCPP 1.6 Security Profile 1)")
    parser.add_argument("--credentials", metavar="PATH",
                        help="credentials file (default: server.credentials_path in config/site_config.json)")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="add ids (a random password each) or set new passwords")
    add.add_argument("ids", nargs="+", metavar="ID")
    add.add_argument("--replace", action="store_true", help="give existing ids a new password")
    add.add_argument("--prompt", action="store_true", help="type the password instead of generating one")
    add.add_argument("--password-file", metavar="PATH",
                     help="also save the plain passwords here, for the simulators (development only)")
    remove = commands.add_parser("remove", help="remove ids")
    remove.add_argument("ids", nargs="+", metavar="ID")
    commands.add_parser("list", help="list the ids that have a password")
    args = parser.parse_args(argv)
    path = args.credentials or _default_credentials_path()
    try:
        {"add": _cli_add, "remove": _cli_remove, "list": _cli_list}[args.command](args, path)
    except CredentialsError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
