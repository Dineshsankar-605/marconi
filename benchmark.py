"""Reproducible byte measurements for the README "Bytes on the wire" table.

Usage: python benchmark.py            # offline measurements only
       python benchmark.py --https    # also fetch one live HTTPS page for comparison

TLS numbers come from an in-memory TLS 1.3 handshake (ssl.MemoryBIO) using throwaway
certificates in a temp folder; the real cert.pem / key.pem / offline_cache.db are never touched.
"""

import argparse
import datetime
import ipaddress
import ssl
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

import seed_cache
from demo import DB_FILE

GSM_BPS = 9_600
SAMPLE_SELECTOR = "/ask mayday pan-pan securite vhf radio procedure"
HTTPS_QUERY = "IMD cyclone alert Bay of Bengal"


def gsm_seconds(n_bytes: int) -> str:
    return f"{n_bytes * 8 / GSM_BPS:.2f} s"


def root_menu_bytes() -> int:
    # Imported lazily: server.py pulls in ddgs / google-genai.
    import server

    return len(server.ROOT_MENU.encode("utf-8"))


def write_cert(folder: Path, kind: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1()) if kind == "ecdsa" else rsa.generate_private_key(65537, 2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / f"{kind}_cert.pem", folder / f"{kind}_key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


def tls_exchange_bytes(cert_path: Path, key_path: Path, request: bytes, response: bytes) -> tuple[int, int]:
    """Return (handshake_bytes, total_bytes) for a TLS 1.3 handshake plus one request/response."""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    client_ctx = ssl.create_default_context(cafile=cert_path)
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    cli = client_ctx.wrap_bio(c_in, c_out, server_hostname="localhost")
    srv = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    wire = 0

    def pump() -> None:
        nonlocal wire
        for src, dst in ((c_out, s_in), (s_out, c_in)):
            data = src.read()
            wire += len(data)
            if data:
                dst.write(data)

    def step(obj, fn) -> bool:
        try:
            fn()
            return True
        except ssl.SSLWantReadError:
            return False

    cli_done = srv_done = False
    for _ in range(20):
        cli_done = cli_done or step(cli, cli.do_handshake)
        pump()
        srv_done = srv_done or step(srv, srv.do_handshake)
        pump()
        if cli_done and srv_done:
            break
    if not (cli_done and srv_done):
        raise RuntimeError("in-memory TLS handshake did not complete")
    handshake = wire

    cli.write(request)
    pump()
    srv.read(len(request) + 64)  # server reads the selector
    srv.write(response)
    pump()
    received = b""
    while len(received) < len(response):
        received += cli.read(len(response))
        pump()
    assert received == response
    return handshake, wire


def https_page_bytes(query: str) -> tuple[str, int, int]:
    """Headers + raw HTML for the same Wikipedia search the client's demo race uses."""
    url = f"https://en.wikipedia.org/w/index.php?search={urllib.parse.quote_plus(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": "SeaLiteDemo/1.0 (https://github.com/sealite)"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        headers = sum(len(k) + len(v) + 4 for k, v in resp.getheaders())
        body = len(resp.read())
    return url, headers, body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--https", action="store_true", help="also fetch one live HTTPS page")
    args = parser.parse_args()

    payloads = {sel: payload for sel, _, payload in seed_cache.MARITIME_PACKS}
    sizes = [len(p.encode("utf-8")) for p in payloads.values()]
    request = f"{SAMPLE_SELECTOR}\r\n".encode("utf-8")
    response = payloads[SAMPLE_SELECTOR].encode("utf-8")
    menu = root_menu_bytes()

    rows: list[tuple[str, int | None, str]] = [
        ("RFC 1436 request (selector + CRLF)", len(request), f"`{SAMPLE_SELECTOR}\\r\\n`"),
        ("RFC 1436 root menu (`/`)", menu, "`len(server.ROOT_MENU)`"),
        ("Verified pack payload (smallest)", min(sizes), "15 packs in `seed_cache.py`"),
        ("Verified pack payload (largest)", max(sizes), "15 packs in `seed_cache.py`"),
        ("All 15 verified packs combined", sum(sizes), "sum of payloads"),
    ]

    with tempfile.TemporaryDirectory() as tmp:
        for kind, label in (("ecdsa", "ECDSA P-256"), ("rsa", "RSA-2048")):
            cert_path, key_path = write_cert(Path(tmp), kind)
            handshake, total = tls_exchange_bytes(cert_path, key_path, request, response)
            rows.append((f"TLS 1.3 handshake, {label} cert", handshake, "in-memory `ssl.MemoryBIO`, both directions"))
            rows.append((f"Full MAYDAY fetch over TLS 1.3, {label}", total, "handshake + request + encrypted response"))

    db_note = f"`{DB_FILE.name}` file size {DB_FILE.stat().st_size:,} B" if DB_FILE.exists() else "DB not seeded"
    rows.append(("SQLite FTS5 offline lookup (network)", 0, f"local only; {db_note}"))

    https_note = ""
    if args.https:
        try:
            url, headers, body = https_page_bytes(HTTPS_QUERY)
            rows.append(("HTTPS search page (headers + raw HTML)", headers + body, f"`{url}`, excludes TLS, CSS, JS, images"))
            https_note = f" HTTPS row fetched {datetime.date.today().isoformat()}."
        except OSError as exc:
            rows.append(("HTTPS search page (headers + raw HTML)", None, f"fetch failed: {exc}"))

    print("| Item | Bytes | 2G GSM (9.6 kbps) | Method |")
    print("|---|---:|---:|---|")
    for label, n, method in rows:
        if n is None:
            print(f"| {label} | n/a | n/a | {method} |")
        else:
            print(f"| {label} | {n:,} | {gsm_seconds(n)} | {method} |")
    print()
    print(
        f"_Generated by `python benchmark.py{' --https' if args.https else ''}` "
        f"on Python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}.{https_note}_"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
