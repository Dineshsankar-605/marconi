import datetime
import ipaddress
import os
import socket
import ssl
import threading
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from ddgs import DDGS
from google import genai

HOST = "0.0.0.0"
PORT = 7070
CERT_FILE = "cert.pem"
KEY_FILE = "key.pem"

ROOT_MENU = (
    "i=== SEALITE MARITIME EMERGENCY GATEWAY ===\tfake\tlocalhost\t7070\r\n"
    "1Water Purification Steps\t/water\tlocalhost\t7070\r\n"
    "0Live Cyclonic Weather Alert\t/ask IMD cyclone alert Bay of Bengal today\tlocalhost\t7070\r\n"
    "0Maritime Distress Frequencies\t/ask international maritime distress frequencies gmdss\tlocalhost\t7070\r\n"
    ".\r\n"
)

WATER_MENU = (
    "i=== SEALITE WATER PURIFICATION MENU ===\tfake\tlocalhost\t7070\r\n"
    "01. Boiling & bleach disinfection\t/ask emergency drinking water boiling bleach disinfection\tlocalhost\t7070\r\n"
    "02. Life raft water rationing\t/ask life raft drinking water rationing and seawater safety\tlocalhost\t7070\r\n"
    "03. Dehydration & ORS recipe\t/ask dehydration oral rehydration solution ors recipe\tlocalhost\t7070\r\n"
    ".\r\n"
)


def ensure_certificates():
    """Generate a lightweight ECDSA TLS certificate only if cert.pem or key.pem is missing."""
    if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE):
        return

    print("[*] TLS certificate missing. Generating lightweight ECDSA cert.pem & key.pem...", flush=True)
    key = ec.generate_private_key(ec.SECP256R1())

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "IN"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SeaLite Maritime Emergency Gateway"),
        x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
    ])

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            ]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    with open(KEY_FILE, "wb") as f:
        f.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )

    with open(CERT_FILE, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))

    print(f"[*] Generated {CERT_FILE} ({os.path.getsize(CERT_FILE)} bytes) and {KEY_FILE}.", flush=True)


def fetch_web_and_summarize(query: str) -> str:
    print(f"\n[1/3] Searching the web for: '{query}'...", flush=True)
    snippets = []
    try:
        results = DDGS(timeout=5).text(query, max_results=3)
        for r in results:
            snippets.append(f"- {r.get('title', '')}: {r.get('body', '')}")
        print(f"[1/3] Found {len(snippets)} web results.", flush=True)
    except Exception as e:
        print(f"[1/3] Web search skipped ({e}).", flush=True)

    raw_web_text = "\n".join(snippets) if snippets else "No live web results. Use verified emergency knowledge."

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        msg = "ERROR: GEMINI_API_KEY is not set in the server terminal."
        print(f"[2/3] {msg}", flush=True)
        return msg + "\r\n.\r\n"

    ai_client = genai.Client(api_key=api_key)
    prompt = f"""<role>
You are a text-only emergency Gopher gateway for a terminal device with NO web browser.
</role>

<rules>
1. NEVER include URLs, website names, or instructions to visit a link, news channel, or app.
2. Output plain ASCII text only (no markdown, no bolding, no bullet symbols).
3. Extract hard facts only: temperatures, wind speeds, alerts, radio frequencies, or numbered action steps.
4. If the query asks for local weather or disaster alerts without naming a city or region, reply ONLY with: Specify location. Example: IMD weather alert Chennai today
5. Keep the entire response under 480 characters.
</rules>

<example>
Query: IMD weather alert Chennai today
Output: LOC: Chennai | TEMP: 28-31C | SKY: Light-moderate rain | WIND: 30-40 km/h | ALERT: IMD thunderstorm and lightning warning active.
</example>

<web_context>
{raw_web_text}
</web_context>

<user_query>
{query}
</user_query>

Based on the web context above, write the final plain-text output under 480 characters:"""

    print("[2/3] Asking Gemini AI to summarize...", flush=True)
    last_error = ""
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash"):
        try:
            response = ai_client.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            summary = response.text.strip().encode("ascii", errors="ignore").decode("ascii")
            clean_answer = summary[:480].rsplit(" ", 1)[0] if len(summary) > 480 else summary
            print(f"[3/3] Success with {model_name}! Sending answer ({len(clean_answer)} bytes):\n      {clean_answer}", flush=True)
            return clean_answer + "\r\n.\r\n"
        except Exception as e:
            last_error = str(e)
            print(f"[2/3] Model {model_name} failed, trying next...", flush=True)

    error_reply = f"AI Error: {last_error[:240]}"
    print(f"[3/3] All models failed: {last_error}", flush=True)
    return error_reply + "\r\n.\r\n"


def route_request(selector: str) -> str:
    selector = selector.strip()
    if selector == "/ping":
        return "PONG\r\n.\r\n"
    if selector in ("", "/"):
        return ROOT_MENU
    if selector == "/water":
        return WATER_MENU
    if selector.startswith("/ask "):
        return fetch_web_and_summarize(selector[5:].strip())
    return fetch_web_and_summarize(selector)


def handle_client(raw_conn: socket.socket, context: ssl.SSLContext):
    """Safely handle TLS handshake and Gopher request inside an isolated thread."""
    try:
        raw_conn.settimeout(30.0)
        with context.wrap_socket(raw_conn, server_side=True) as tls_conn:
            selector = tls_conn.recv(1024).decode("utf-8", errors="ignore")
            if not selector:
                return
            payload = route_request(selector)
            tls_conn.sendall(payload.encode("utf-8"))
    except (OSError, ssl.SSLError):
        pass
    finally:
        try:
            raw_conn.close()
        except OSError:
            pass


def start_server():
    ensure_certificates()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw_sock:
        raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        raw_sock.bind((HOST, PORT))
        raw_sock.listen(10)
        raw_sock.settimeout(1.0)
        print(f"[*] Server is READY and listening on port {PORT} (TLS 1.3)", flush=True)
        print("[*] Press Ctrl+C anytime to stop cleanly.", flush=True)

        try:
            while True:
                try:
                    raw_conn, _ = raw_sock.accept()
                except socket.timeout:
                    continue
                threading.Thread(
                    target=handle_client,
                    args=(raw_conn, context),
                    daemon=True,
                ).start()
        except KeyboardInterrupt:
            print("\n[*] Server stopped.", flush=True)


if __name__ == "__main__":
    start_server()