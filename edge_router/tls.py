"""TLS for the charger connections (wss://) and the dashboard (https://): with the
passwords from auth.py, this is OCPP 1.6 Security Profile 2.

The server presents a certificate; each charger checks it against the certificate
authority (CA) it was told to trust, then sends its password inside the encrypted
connection. Nobody on the network can read the passwords or the data, or pose as the
server. TLS 1.2 is the minimum, as the OCPP 1.6 security whitepaper requires.

On a real site, use a certificate from your organization's CA (or one the charger
vendor's documentation names), issued for the name or address the chargers connect to.
For development and testing, this module can make a private CA and a server
certificate with openssl:

    python -m edge_router.tls dev-certs                       # config/tls/, for localhost
    python -m edge_router.tls dev-certs --host 192.168.1.20 --host gw.site.local

Then load config/tls/ca.pem into each charger as the CSMS root certificate, and set
server.tls_cert_path / server.tls_key_path to server.pem / server.key.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

MIN_TLS_VERSION = ssl.TLSVersion.TLSv1_2
DEV_CA_DAYS = 3650
DEV_CERT_DAYS = 825         # the longest validity many TLS clients accept for a server certificate
DEV_FILES = ("ca.key", "ca.pem", "server.key", "server.pem")


class TLSError(ValueError):
    """A certificate or key is missing, unreadable or unusable."""


def server_context(cert_path, key_path) -> ssl.SSLContext:
    """TLS 1.2+ server context. Raises TLSError with a clear message on any problem,
    including a key that does not belong to the certificate."""
    for name, path in (("certificate", cert_path), ("private key", key_path)):
        if not Path(path).is_file():
            raise TLSError(f"TLS {name} {path} not found")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = MIN_TLS_VERSION
    try:
        context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    except ssl.SSLError as error:
        raise TLSError(f"cannot use TLS certificate {cert_path} with key {key_path}: {error.reason or error} "
                       f"(is the key the one for this certificate, and both in PEM format?)") from None
    except OSError as error:
        raise TLSError(f"cannot read TLS certificate or key: {error}") from None
    return context


def client_context(ca_path=None) -> ssl.SSLContext:
    """For the simulators: verify the server's certificate and name, TLS 1.2+.
    ca_path: the CA to trust (e.g. config/tls/ca.pem); None trusts the system's CAs."""
    if ca_path is not None and not Path(ca_path).is_file():
        raise TLSError(f"CA file {ca_path} not found")
    try:
        context = ssl.create_default_context(cafile=None if ca_path is None else str(ca_path))
    except (ssl.SSLError, OSError) as error:
        raise TLSError(f"cannot load CA file {ca_path}: {error}") from None
    context.minimum_version = MIN_TLS_VERSION
    return context


def key_file_too_open(key_path) -> bool:
    """True if users other than the owner can read the private key."""
    try:
        return bool(stat.S_IMODE(Path(key_path).stat().st_mode) & 0o077)
    except OSError:
        return False


# ----------------------------------------------------------------------------- dev certificates

def _openssl():
    path = shutil.which("openssl")
    if path is None:
        raise TLSError("openssl not found: install it, or use certificates from your CA")
    return path


def _run(*args):
    result = subprocess.run([_openssl(), *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise TLSError(f"openssl {args[0]} failed: {result.stderr.strip()}")


def _subject_alt_names(hosts) -> str:
    names = []
    for host in hosts:
        if not isinstance(host, str) or not host or any(c in host for c in ",=\n\r\t "):
            raise TLSError(f"invalid host name {host!r}")
        try:
            names.append(f"IP:{ipaddress.ip_address(host)}")
        except ValueError:
            names.append(f"DNS:{host}")
    if not names:
        raise TLSError("give at least one host name or address")
    return ",".join(names)


def make_dev_certificates(out_dir, hosts=("localhost", "127.0.0.1", "::1"), *, force=False) -> dict[str, Path]:
    """A private CA plus a server certificate it signed, valid for `hosts`. For development
    and testing; private keys are written readable by the owner only.
    Returns {"ca": ca.pem, "cert": server.pem, "key": server.key}."""
    out_dir = Path(out_dir)
    targets = {name: out_dir / name for name in DEV_FILES}
    existing = [str(path) for path in targets.values() if path.exists()]
    if existing and not force:
        raise TLSError(f"already exists: {', '.join(existing)} (use --force to replace)")
    san = _subject_alt_names(hosts)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir) as work:
        work = Path(work)
        os.chmod(work, 0o700)
        ca_key, ca_pem = work / "ca.key", work / "ca.pem"
        key, csr, pem = work / "server.key", work / "server.csr", work / "server.pem"
        ext = work / "server.ext"
        _run("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(ca_key))
        _run("req", "-x509", "-new", "-key", str(ca_key), "-sha256", "-days", str(DEV_CA_DAYS),
             "-subj", "/CN=edge-ocpp-router development CA", "-out", str(ca_pem),
             "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-addext", "subjectKeyIdentifier=hash")
        _run("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key))
        _run("req", "-new", "-key", str(key), "-subj", f"/CN={hosts[0]}", "-out", str(csr))
        ext.write_text("basicConstraints=critical,CA:FALSE\n"
                       "keyUsage=critical,digitalSignature,keyEncipherment\n"
                       "extendedKeyUsage=serverAuth\n"
                       f"subjectAltName={san}\n"
                       "subjectKeyIdentifier=hash\n"
                       "authorityKeyIdentifier=keyid,issuer\n")
        _run("x509", "-req", "-in", str(csr), "-CA", str(ca_pem), "-CAkey", str(ca_key),
             "-CAcreateserial", "-sha256", "-days", str(DEV_CERT_DAYS), "-extfile", str(ext), "-out", str(pem))
        for private in (ca_key, key):
            os.chmod(private, 0o600)
        for name in DEV_FILES:
            os.replace(work / name, targets[name])
    return {"ca": targets["ca.pem"], "cert": targets["server.pem"], "key": targets["server.key"]}


def cli(argv=None):
    from edge_router.config import CONFIG_DIR

    parser = argparse.ArgumentParser(prog="python -m edge_router.tls",
                                     description="TLS certificates for development and testing")
    commands = parser.add_subparsers(dest="command", required=True)
    dev = commands.add_parser("dev-certs", help="make a private CA and a server certificate (not for production)")
    dev.add_argument("--out", default=str(CONFIG_DIR / "tls"), help="directory (default: config/tls)")
    dev.add_argument("--host", action="append", metavar="NAME_OR_IP",
                     help="a name or address the chargers connect to; repeat for several "
                          "(default: localhost, 127.0.0.1, ::1)")
    dev.add_argument("--force", action="store_true", help="replace existing files")
    args = parser.parse_args(argv)
    try:
        paths = make_dev_certificates(args.out, tuple(args.host) if args.host else
                                      ("localhost", "127.0.0.1", "::1"), force=args.force)
    except TLSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"made a development CA and server certificate in {args.out}:\n"
          f"  {paths['ca']}    load into each charger as the CSMS root certificate\n"
          f"  {paths['cert']}  set as server.tls_cert_path\n"
          f"  {paths['key']}  set as server.tls_key_path (keep private)\n"
          f"  ca.key is the CA's private key: keep it private; it can sign certificates the chargers trust.\n"
          f"For production, use certificates from your organization's CA instead.")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
