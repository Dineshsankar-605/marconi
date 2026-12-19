"""Reproducible byte measurements for the README "Bytes on the wire" table.

Usage: python benchmark.py            # offline measurements only
       python benchmark.py --https    # also fetch the HTTPS search page the race uses

TLS numbers come from an in-memory TLS 1.3 handshake (ssl.MemoryBIO) using throwaway
certificates in a temp folder; the real cert.pem / key.pem / offline_cache.db are never
touched (the database is only stat()-ed for its size).
"""

import argparse
import datetime
import ipaddress
import os
import ssl
import sys
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import quote

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

import cache
import seed_cache

LINK_SPEEDS_BPS = (("40 kbps", 40_000), ("9.6 kbps", 9_600), ("2.4 kbps", 2_400))
SAMPLE_QUERY = "why is the sky blue"
GEMTEXT_HEADER = b"20 text/gemini; charset=utf-8\r\n"


def transfer_seconds(n_bytes: int, bps: int) -> str:
    return f"{n_bytes * 8 / bps:.2f} s"


def root_capsule() -> str:
    # Imported lazily: server.py pulls in ddgs / google-genai.
    import server

    return server.ROOT_CAPSULE


def seed_response(payload: str) -> bytes:
    return GEMTEXT_HEADER + cache.with_footer(payload, "seed_pack").encode("utf-8")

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


# A typical browser request and a typical small-origin response header set (nginx-style),
# used to serve the *same* Gemtext payload over HTTPS. This isolates protocol overhead
# from content size: the body bytes are identical to the Gemini response body.
PLAIN_HTTP_REQUEST_HEADERS = (
    ("Host", "localhost"),
    ("User-Agent", "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Mobile Safari/537.36"),
    ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
    ("Accept-Language", "en-US,en;q=0.9"),
    ("Accept-Encoding", "gzip, deflate, br"),
    ("Connection", "keep-alive"),
)
PLAIN_HTTP_RESPONSE_HEADERS = (
    ("Server", "nginx"),
    ("Date", "Mon, 01 Jan 2026 00:00:00 GMT"),
    ("Content-Type", "text/plain; charset=utf-8"),
    ("Connection", "keep-alive"),
    ("Cache-Control", "max-age=300"),
    ("Strict-Transport-Security", "max-age=31536000; includeSubDomains"),
    ("X-Content-Type-Options", "nosniff"),
)


def plain_https_exchange(query: str, body: bytes) -> tuple[bytes, bytes]:
    """HTTP/1.1 request and response carrying ``body`` with typical headers."""
    req_lines = [f"GET /search?q={quote(query, safe='')} HTTP/1.1"]
    req_lines += [f"{k}: {v}" for k, v in PLAIN_HTTP_REQUEST_HEADERS]
    resp_lines = ["HTTP/1.1 200 OK"] + [f"{k}: {v}" for k, v in PLAIN_HTTP_RESPONSE_HEADERS]
    resp_lines.append(f"Content-Length: {len(body)}")
    request = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii")
    response = ("\r\n".join(resp_lines) + "\r\n\r\n").encode("ascii") + body
    return request, response


def https_page_bytes(query: str) -> tuple[str, int, int]:
    """Status line + headers + raw (still compressed) body of the page the race fetches."""
    from web_app import HTTPS_USER_AGENT, wikipedia_search_url

    url = wikipedia_search_url(query)
    req = urllib.request.Request(url, headers={"User-Agent": HTTPS_USER_AGENT, "Accept-Encoding": "gzip, deflate"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        status_line = len(f"HTTP/1.1 {resp.status} {resp.reason}\r\n")
        headers = status_line + sum(len(k) + len(v) + 4 for k, v in resp.getheaders()) + 2
        body = len(resp.read())  # urllib does not decode gzip, so this is the wire size
    return url, headers, body


def protocol_vs_payload_lines(gemini_total: int, plain_total: int, plain_response: int,
                              html_response: int | None) -> list[str]:
    """Split the saving into protocol overhead (same payload) and content size (full HTML)."""
    protocol = plain_total - gemini_total
    lines = [
        f"**Protocol vs payload** (`{SAMPLE_QUERY}`, ECDSA P-256, TLS 1.3 handshake included on both sides):",
        "",
        f"* Protocol overhead: Gemini {gemini_total:,} B vs HTTPS with the same payload {plain_total:,} B "
        f"= {protocol:,} B ({protocol / plain_total:.0%}) saved by the protocol alone.",
    ]
    if html_response is None:
        lines.append("* Content size: run with `--https` to compare against the full HTML search page.")
    else:
        content = html_response - plain_response
        lines.append(
            f"* Content size: HTTPS HTML page {html_response:,} B vs the same-payload HTTPS response "
            f"{plain_response:,} B (headers + body, TLS excluded) = {content:,} B "
            f"({content / html_response:.0%}) saved by the minimal Gemtext payload."
        )
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--https", action="store_true", help="also fetch the live HTTPS search page")
    args = parser.parse_args()

    payloads = {query: payload for query, _, payload in seed_cache.SEED_PACKS}
    responses = {query: seed_response(payload) for query, payload in payloads.items()}
    sizes = [len(r) for r in responses.values()]
    count = len(sizes)
    request = (f"gemini://localhost/search?{quote(SAMPLE_QUERY, safe='')}\r\n").encode("utf-8")
    response = responses[SAMPLE_QUERY]
    capsule = GEMTEXT_HEADER + root_capsule().encode("utf-8")

    rows: list[tuple[str, int | None, str]] = [
        ("Gemini request (URL + CRLF)", len(request), f"`{request.decode().strip()}\\r\\n`"),
        ("`20` response header", len(GEMTEXT_HEADER), "`20 text/gemini; charset=utf-8\\r\\n`"),
        ("Root capsule response (`/`)", len(capsule), "header + `server.ROOT_CAPSULE`"),
        ("Seed pack response (smallest)", min(sizes), f"header + body + footer, {count} packs"),
        ("Seed pack response (largest)", max(sizes), f"header + body + footer, {count} packs"),
        (f"All {count} seed pack responses combined", sum(sizes), "sum of responses"),
    ]

    gemini_body = response[len(GEMTEXT_HEADER):]
    plain_request, plain_response = plain_https_exchange(SAMPLE_QUERY, gemini_body)
    gemini_total = plain_total = None
    with tempfile.TemporaryDirectory() as tmp:
        for kind, label in (("ecdsa", "ECDSA P-256"), ("rsa", "RSA-2048")):
            cert_path, key_path = write_cert(Path(tmp), kind)
            handshake, total = tls_exchange_bytes(cert_path, key_path, request, response)
            rows.append((f"TLS 1.3 handshake, {label} cert", handshake, "in-memory `ssl.MemoryBIO`, both directions"))
            if kind == "ecdsa":
                gemini_total = total
                rows.append((f"Full Gemini fetch over TLS 1.3, {label}", total,
                             "handshake + request + encrypted response"))
                _, plain_total = tls_exchange_bytes(cert_path, key_path, plain_request, plain_response)
                rows.append((f"HTTPS fetch of the same {len(gemini_body)} B payload, {label}", plain_total,
                             f"same TLS 1.3 handshake; HTTP/1.1 request {len(plain_request)} B + "
                             f"response headers {len(plain_response) - len(gemini_body)} B (typical, modeled) "
                             "+ identical Gemtext body"))

    db_path = Path(cache.DB_PATH)
    db_note = f"`{db_path.name}` file size {os.path.getsize(db_path):,} B" if db_path.exists() else "DB not seeded"
    rows.append(("SQLite FTS5 cache lookup (Offline profile)", 0, f"local only; {db_note}"))

    https_note = ""
    html_response_bytes: int | None = None
    if args.https:
        try:
            url, headers, body = https_page_bytes(SAMPLE_QUERY)
            html_response_bytes = headers + body
            rows.append(("HTTPS search page (headers + raw body)", headers + body,
                         f"`{url}`, {headers:,} B headers + {body:,} B body; excludes TLS, CSS, JS, images"))
            https_note = f" HTTPS row fetched {datetime.date.today().isoformat()}."
        except OSError as exc:
            rows.append(("HTTPS search page (headers + raw body)", None, f"fetch failed: {exc}"))

    speed_cols = " | ".join(label for label, _ in LINK_SPEEDS_BPS)
    print(f"| Item | Bytes | {speed_cols} | Method |")
    print("|---|---:|" + "---:|" * len(LINK_SPEEDS_BPS) + "---|")
    for label, n, method in rows:
        if n is None:
            print(f"| {label} | n/a | " + "n/a | " * len(LINK_SPEEDS_BPS) + f"{method} |")
        else:
            times = " | ".join(transfer_seconds(n, bps) for _, bps in LINK_SPEEDS_BPS)
            print(f"| {label} | {n:,} | {times} | {method} |")
    print()
    for line in protocol_vs_payload_lines(gemini_total, plain_total, len(plain_response), html_response_bytes):
        print(line)
    print()
    print(
        f"_Generated by `python benchmark.py{' --https' if args.https else ''}` "
        f"on Python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}.{https_note}_"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())