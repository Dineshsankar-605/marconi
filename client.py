import random
import re
import socket
import sqlite3
import ssl
import time
import urllib.parse
import urllib.request
from rich.markup import escape
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 7070
CERT_FILE = "cert.pem"
DB_PATH = "offline_cache.db"
DEMO_TIMEOUT_SEC = 10.0
SERVER_ERROR_PREFIXES = ("ERROR:", "AI Error:")

SPINNER_FRAMES = ("|", "/", "-", "\\")
GRIT_GLYPHS = "▓▒░█"

# (Label, bits_per_second) -> None = full Wi-Fi speed, 0 = dead network
SPEED_PROFILES: dict[str, tuple[str, int | None]] = {
    "spd-wifi": ("Wi-Fi / 4G", None),
    "spd-gprs": ("2G GPRS (40 kbps)", 40_000),
    "spd-gsm": ("2G GSM (9.6 kbps)", 9_600),
    "spd-sat": ("Ultra-Low (2.4 kbps)", 2_400),
    "spd-off": ("Offline (0 kbps)", 0),
}

PRELOADED_PACK_SELECTORS = {
    "/ask mayday pan-pan securite vhf radio procedure",
    "/ask international maritime distress frequencies gmdss",
    "/ask india coast guard mrcc sar emergency contacts",
    "/ask maritime visual distress signals flares colregs",
    "/ask man overboard mob immediate recovery actions",
    "/ask abandon ship and life raft survival procedure",
    "/ask life raft drinking water rationing and seawater safety",
    "/ask cold water immersion hypothermia help huddle rewarming",
    "/ask drowning rescue and adult cpr resuscitation steps",
    "/ask shipboard fire fighting engine room electrical oil fire",
    "/ask tropical cyclone hurricane vessel avoidance at sea",
    "/ask severe bleeding direct pressure and tourniquet steps",
    "/ask thermal electrical chemical burn emergency first aid",
    "/ask emergency drinking water boiling bleach disinfection",
    "/ask dehydration oral rehydration solution ors recipe",
}
PRELOADED_PACK_SELECTORS_LOWER = {s.lower() for s in PRELOADED_PACK_SELECTORS}


def is_verified_selector(selector: str) -> bool:
    """Case-insensitive check so mixed-case selectors cannot bypass or shadow verified packs."""
    return selector.lower() in PRELOADED_PACK_SELECTORS_LOWER


# Stop words excluded from offline FTS5 matching so unrelated queries never false-match
STOP_WORDS = {
    "a", "an", "the", "and", "or", "for", "to", "in", "on", "of", "at", "by",
    "with", "from", "how", "do", "does", "what", "when", "where", "is", "are",
    "be", "can", "i", "we", "you", "my", "our", "if", "steps", "guide", "help",
    "emergency", "maritime", "sea", "boat", "ship", "procedure", "instructions",
    "safety", "rules", "info", "information", "please", "tell", "me", "about",
}

HIGH_SIGNAL_TERMS = {
    "mayday", "pan", "securite", "vhf", "dsc", "gmdss", "epirb", "navtex",
    "sart", "1554", "mrcc", "icg", "coast", "flare", "flares", "smoke", "sos",
    "colregs", "mob", "overboard", "abandon", "liferaft", "raft", "seawater",
    "ration", "rationing", "hypothermia", "cold", "immersion", "help", "huddle",
    "drowning", "cpr", "resuscitation", "aed", "fire", "engine", "electrical",
    "cyclone", "hurricane", "storm", "semicircle", "bleeding", "tourniquet",
    "burn", "burns", "chemical", "boil", "boiling", "bleach", "disinfection",
    "ors", "dehydration", "rehydration", "frequencies", "frequency", "radio",
}


def init_cache() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS cache (
                selector TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                saved_at REAL NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'live_cache',
                source_ref TEXT NOT NULL DEFAULT ''
            )
        """)
        # Seamless schema migration for existing DB files
        existing_cols = {row[1] for row in cur.execute("PRAGMA table_info(cache)").fetchall()}
        if "source_type" not in existing_cols:
            cur.execute("ALTER TABLE cache ADD COLUMN source_type TEXT NOT NULL DEFAULT 'live_cache'")
        if "source_ref" not in existing_cols:
            cur.execute("ALTER TABLE cache ADD COLUMN source_ref TEXT NOT NULL DEFAULT ''")
        cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS cache_fts USING fts5(selector, payload)")
        conn.commit()


def save_to_cache(selector: str, payload: str) -> None:
    # Never overwrite a curated verified offline pack with an unverified live AI summary
    if is_verified_selector(selector):
        return
    # Never cache server failures (missing API key, all Gemini models failed)
    if payload.lstrip().startswith(SERVER_ERROR_PREFIXES):
        return
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT OR REPLACE INTO cache (selector, payload, saved_at, source_type, source_ref)
            VALUES (?, ?, ?, 'live_cache', 'Live AI Summary')
            """,
            (selector, payload, time.time()),
        )
        first_line = payload.splitlines()[0] if payload.splitlines() else ""
        if first_line.count("\t") < 3:
            cur.execute("DELETE FROM cache_fts WHERE selector = ?", (selector,))
            cur.execute("INSERT INTO cache_fts (selector, payload) VALUES (?, ?)", (selector, payload))
        conn.commit()


def clear_live_cache() -> int:
    """Clear all user-queried cached entries while preserving verified offline maritime packs."""
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT selector FROM cache WHERE source_type != 'verified_pack'"
        )
        stale_selectors = [row[0] for row in cur.fetchall()]
        for sel in stale_selectors:
            cur.execute("DELETE FROM cache WHERE selector = ?", (sel,))
            cur.execute("DELETE FROM cache_fts WHERE selector = ?", (sel,))
        conn.commit()
    return len(stale_selectors)


def _extract_keywords(query: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", query.lower().replace("/ask", " "))
    return [t for t in raw_tokens if len(t) >= 2 and t not in STOP_WORDS]


def search_offline_cache(query: str) -> tuple[str, bool, str, str]:
    """
    Safety-hardened offline lookup.
    Returns: (payload, found, matched_selector, source_type)
    Refuses weak/unrelated FTS5 matches so emergency users are never misled.
    """
    norm_query = query.strip()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        # 1. Exact selector match (highest trust)
        cur.execute(
            "SELECT payload, selector, source_type FROM cache WHERE LOWER(selector) = LOWER(?) "
            "ORDER BY (source_type = 'verified_pack') DESC, rowid ASC LIMIT 1",
            (norm_query,),
        )
        row = cur.fetchone()
        if row:
            return row[0], True, row[1], row[2]

        keywords = _extract_keywords(norm_query)
        if not keywords:
            return (
                "NO VERIFIED OFFLINE MATCH FOUND.\n"
                "Do not guess during an emergency. Use VHF Ch 16 (156.8 MHz), DSC Ch 70, "
                "or call Indian Coast Guard SAR 1554.\r\n.\r\n",
                False,
                "",
                "none",
            )

        # 2. Strict AND match across meaningful keywords
        if len(keywords) >= 2:
            and_expr = " AND ".join(keywords[:6])
            cur.execute(
                "SELECT selector, payload FROM cache_fts WHERE cache_fts MATCH ? ORDER BY rank LIMIT 1",
                (and_expr,),
            )
            hit = cur.fetchone()
            if hit:
                sel, payload = hit
                cur.execute("SELECT source_type FROM cache WHERE selector = ?", (sel,))
                st_row = cur.fetchone()
                return payload, True, sel, (st_row[0] if st_row else "live_cache")

        # 3. Controlled OR match — requires strong domain keyword overlap (no false positives)
        or_expr = " OR ".join(keywords[:8])
        cur.execute(
            "SELECT selector, payload FROM cache_fts WHERE cache_fts MATCH ? ORDER BY rank LIMIT 3",
            (or_expr,),
        )
        candidates = cur.fetchall()
        kw_set = set(keywords)

        best_match = None
        best_score = 0
        for sel, payload in candidates:
            doc_tokens = set(re.findall(r"[a-z0-9]+", f"{sel} {payload}".lower()))
            overlap = kw_set & doc_tokens
            # Require at least 2 overlapping keywords, OR 1 exact high-signal maritime/medical term
            if len(overlap) >= 2 or (len(overlap) == 1 and bool(overlap & HIGH_SIGNAL_TERMS)):
                score = len(overlap) * 2 + (3 if sel in PRELOADED_PACK_SELECTORS else 0)
                if score > best_score:
                    best_score = score
                    best_match = (sel, payload)

        if best_match:
            sel, payload = best_match
            cur.execute("SELECT source_type FROM cache WHERE selector = ?", (sel,))
            st_row = cur.fetchone()
            return payload, True, sel, (st_row[0] if st_row else "live_cache")

    return (
        "NO VERIFIED OFFLINE MATCH FOUND FOR THIS QUERY.\n"
        "SeaLite will not guess on safety instructions. For immediate maritime assistance:\n"
        "- VHF Channel 16 (156.8 MHz) / DSC Channel 70 (156.525 MHz)\n"
        "- Indian Coast Guard 24x7 SAR Toll-Free: 1554\r\n.\r\n",
        False,
        "",
        "none",
    )


def get_exact_live_cache(selector: str) -> tuple[str, str] | None:
    """Exact (case-insensitive) hit on a previously saved live answer, or None. No fuzzy matching."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT payload, selector FROM cache WHERE LOWER(selector) = LOWER(?) "
            "AND source_type = 'live_cache' LIMIT 1",
            (selector.strip(),),
        ).fetchone()
    return (row[0], row[1]) if row else None


def get_cached_entries(pack_only: bool) -> list[tuple[str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        if pack_only:
            cur.execute(
                "SELECT selector FROM cache WHERE source_type = 'verified_pack' ORDER BY rowid ASC"
            )
        else:
            cur.execute(
                "SELECT selector FROM cache WHERE source_type != 'verified_pack' AND selector LIKE '/ask %' ORDER BY saved_at DESC"
            )
        rows = cur.fetchall()

    items = []
    for (selector,) in rows:
        label = selector.replace("/ask ", "", 1).strip().title()
        items.append((label, selector))
    return items


def looks_truncated(body_text: str) -> bool:
    """Detect if a live LLM/server response appears abruptly cut off mid-sentence."""
    stripped = body_text.strip()
    if len(stripped) < 40:
        return False
    return stripped[-1] not in ".!?:)]\"'"


def make_bar(pct: float, color: str, width: int = 20) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int((pct / 100.0) * width)
    empty = width - filled
    return f"[bold {color}]{'█' * filled}[/][#113611]{'░' * empty}[/] [bold {color}]{pct:5.1f}%[/]"


def make_grit_line(width: int = 44) -> str:
    return "".join(random.choice(GRIT_GLYPHS) for _ in range(width))


class SeaLiteApp(App):
    TITLE = "SEALITE"
    BINDINGS = [
        Binding("f1", "open_gopher", "Menu", show=False),
        Binding("f2", "open_packages", "Packs", show=False),
        Binding("f3", "open_cache", "Cache", show=False),
        Binding("f4", "open_demo", "Demo", show=False),
        Binding("ctrl+x", "clear_cache", "Clear Cache", show=False),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    CSS = """
    * {
        scrollbar-background: #071a07;
        scrollbar-color: #144014;
        scrollbar-color-hover: #39ff14;
        scrollbar-color-active: #e6ffe6;
        scrollbar-corner-color: #071a07;
        scrollbar-size: 1 1;
    }

    Screen {
        background: #030803;
        color: #39ff14;
        padding: 0 1;
    }

    #crt-tube {
        width: 1fr;
        height: 1fr;
        background: #071a07;
        border: round #1b521b;
        padding: 0 1;
    }

    #topbar {
        height: 3;
        background: #071a07;
        border-bottom: solid #113611;
        padding: 0 1;
        margin-bottom: 1;
    }

    #top-left {
        width: 24;
        height: 2;
    }

    #brand-box {
        width: 1fr;
        height: 2;
    }

    #brand {
        width: 100%;
        height: 1;
        text-align: center;
        color: #e6ffe6;
        text-style: bold;
    }

    #brand-sub {
        width: 100%;
        height: 1;
        text-align: center;
        color: #39ff14;
        text-style: bold;
    }

    #top-right {
        width: 24;
        height: 2;
        align-horizontal: right;
        align-vertical: top;
    }

    #proto-tag {
        width: auto;
        height: 1;
        text-align: right;
        color: #66ff47;
        text-style: bold;
    }

    #status-badge {
        width: auto;
        height: 1;
        padding: 0 1;
        text-style: bold;
    }

    .light-green {
        background: #39ff14;
        color: #041204;
    }

    .light-red {
        background: #3d1108;
        color: #ff6b4a;
    }

    .light-blue {
        background: #332b05;
        color: #ffe64d;
    }

    .light-idle {
        background: #0d2b0d;
        color: #3a8f3a;
    }

    /* ---------- NORMAL VIEW ---------- */
    #normal-view {
        height: 1fr;
    }

    #center-pane {
        width: 1fr;
        height: 1fr;
    }

    #query-row {
        height: 3;
        margin-bottom: 1;
    }

    #query-input, #demo-input {
        width: 1fr;
        height: 3;
        background: #0a220a;
        color: #e6ffe6;
        text-style: bold;
        border: round #164716;
        padding: 0 1;
    }

    #query-input > .input--placeholder,
    #demo-input > .input--placeholder {
        color: #2f7d2f;
    }

    #query-input > .input--cursor,
    #demo-input > .input--cursor {
        background: #e6ffe6;
        color: #041204;
    }

    #query-input:focus, #demo-input:focus {
        border: round #39ff14;
        background: #0c290c;
        color: #e6ffe6;
    }

    #ask-btn, #demo-run-btn {
        width: 13;
        min-width: 11;
        height: 3;
        margin-left: 1;
        background: #0b260b;
        color: #39ff14;
        border: round #194f19;
        text-style: bold;
    }

    #ask-btn:hover, #demo-run-btn:hover,
    #ask-btn:focus, #demo-run-btn:focus {
        background: #39ff14;
        color: #041204;
        border: round #e6ffe6;
    }

    #display-scroll {
        height: 1fr;
        background: #071a07;
        border: round #144014;
        border-title-color: #4db84d;
        border-title-background: #071a07;
        border-title-align: left;
        padding: 0 1;
    }

    #query-header {
        height: auto;
        color: #66ff47;
        text-style: bold;
        margin-bottom: 1;
    }

    #answer-view {
        width: 1fr;
        height: auto;
        color: #39ff14;
        text-style: bold;
    }

    #side-panel {
        width: 34;
        height: 1fr;
        background: #071a07;
        border: round #144014;
        border-title-color: #4db84d;
        border-title-background: #071a07;
        border-title-align: left;
        margin-left: 1;
        padding: 0 1;
    }

    .side-title {
        color: #e6ffe6;
        text-style: bold;
    }

    #speed-value {
        height: auto;
        text-style: bold;
        margin-bottom: 1;
    }

    #speed-btn, #clear-cache-btn {
        width: 100%;
        height: 1;
        border: none;
        background: #0e2e0e;
        color: #39ff14;
        text-style: bold;
        margin-bottom: 1;
    }

    #speed-btn:hover, #speed-btn:focus,
    #clear-cache-btn:hover, #clear-cache-btn:focus {
        background: #39ff14;
        color: #041204;
    }

    #clear-cache-btn {
        margin-top: 1;
        color: #ffe64d;
    }

    #bytes-view {
        height: auto;
        text-style: bold;
    }

    #cache-note {
        height: auto;
        color: #48c948;
    }

    /* ---------- SPLIT DEMO VIEW ---------- */
    #demo-view {
        height: 1fr;
        display: none;
    }

    #demo-controls {
        height: 3;
        margin-bottom: 1;
    }

    #speed-row {
        height: 1;
        margin-bottom: 1;
    }

    .spd-btn {
        width: auto;
        min-width: 10;
        height: 1;
        border: none;
        background: #0c290c;
        color: #48c948;
        text-style: bold;
        margin-right: 1;
        padding: 0 1;
    }

    .spd-btn:hover {
        background: #144014;
        color: #e6ffe6;
    }

    .spd-active {
        background: #ffe64d;
        color: #041204;
        text-style: bold;
    }

    .spd-active:hover {
        background: #fff08a;
        color: #041204;
    }

    #demo-split {
        height: 1fr;
    }

    .demo-pane {
        width: 1fr;
        height: 1fr;
        background: #071a07;
        border: round #144014;
        border-title-color: #4db84d;
        border-title-background: #071a07;
        border-title-align: left;
        padding: 0 1;
    }

    #demo-left {
        margin-right: 1;
    }

    .pane-header {
        height: 1;
        margin-bottom: 1;
    }

    .pane-title {
        width: 1fr;
        text-style: bold;
        color: #e6ffe6;
    }

    .pane-light {
        width: auto;
        padding: 0 1;
        text-style: bold;
    }

    .pane-stats {
        height: auto;
        text-style: bold;
        margin-bottom: 1;
    }

    .pane-scroll {
        height: 1fr;
        border-top: solid #113611;
        padding-top: 1;
    }

    #gopher-body, #https-body {
        color: #39ff14;
        text-style: bold;
    }

    /* ---------- BOTTOM MENU ---------- */
    #bottom-menu {
        height: auto;
        background: #071a07;
        border: round #144014;
        border-title-color: #4db84d;
        border-title-background: #071a07;
        border-title-align: left;
        margin-top: 1;
        padding: 0 1;
    }

    #menu-tabs {
        height: 1;
        margin-bottom: 1;
    }

    .tab-btn {
        width: auto;
        min-width: 8;
        height: 1;
        border: none;
        background: #0c290c;
        color: #48c948;
        text-style: bold;
        margin-right: 1;
        padding: 0 1;
    }

    .tab-btn:hover {
        background: #144014;
        color: #e6ffe6;
    }

    .tab-active {
        background: #39ff14;
        color: #041204;
        text-style: bold;
    }

    .tab-active:hover {
        background: #e6ffe6;
        color: #041204;
    }

    #menu-list {
        height: 5;
        background: #071a07;
        color: #39ff14;
        text-style: bold;
        border: none;
        padding: 0;
    }

    #menu-list > .option-list--option-highlighted {
        background: #39ff14;
        color: #041204;
        text-style: bold;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self.menu_selectors: list[str] = []
        self.is_fetching: bool = False
        self.active_speed_id: str = "spd-gsm"
        self.race_id: int = 0
        self.print_seq: int = 0
        self._tick: int = 0
        self.active_tab: str = "tab-gopher"

    def compose(self) -> ComposeResult:
        with Vertical(id="crt-tube"):
            with Horizontal(id="topbar"):
                yield Static("", id="top-left")
                with Vertical(id="brand-box"):
                    yield Static("SEALITE", id="brand")
                    yield Static("Ultra-Low-Bandwidth Maritime Emergency Application", id="brand-sub")
                with Vertical(id="top-right"):
                    yield Static("TLS 1.3 | GOPHER", id="proto-tag")
                    yield Static("◌ CHECKING", id="status-badge", classes="light-blue")

            # 1. NORMAL 2G-CLEAN VIEW
            with Horizontal(id="normal-view"):
                with Vertical(id="center-pane"):
                    with Horizontal(id="query-row"):
                        yield Input(placeholder="Enter maritime emergency query...", id="query-input")
                        yield Button("ASK", id="ask-btn")
                    with VerticalScroll(id="display-scroll"):
                        yield Static("", id="query-header")
                        yield Static(
                            "[bold #39ff14]SeaLite ready — enter a query or open F2:OFFLINE PACKS for verified maritime guides.[bold #e6ffe6]_[/][/]",
                            id="answer-view",
                        )

                with VerticalScroll(id="side-panel"):
                    yield Static("LINK SPEED", classes="side-title")
                    yield Static("[bold #39ff14]Measuring...[/]", id="speed-value")
                    yield Button("↻ Refresh Speed", id="speed-btn")
                    yield Static("[#144014]─────────────────────────────[/]")
                    yield Static("PAYLOAD TELEMETRY", classes="side-title")
                    yield Static("[bold #39ff14]No frame received.[/]", id="bytes-view")
                    yield Button("✕ Clear Live Cache", id="clear-cache-btn")
                    yield Static("", id="cache-note")

            # 2. SPLIT-SCREEN DEMO VIEW
            with Vertical(id="demo-view"):
                with Horizontal(id="demo-controls"):
                    yield Input(
                        placeholder="Query to race SeaLite Gopher vs HTTPS (e.g. IMD cyclone alert Bay of Bengal)...",
                        id="demo-input",
                    )
                    yield Button("RACE", id="demo-run-btn")

                with Horizontal(id="speed-row"):
                    yield Button("Wi-Fi / 4G", id="spd-wifi", classes="spd-btn")
                    yield Button("2G GPRS (40k)", id="spd-gprs", classes="spd-btn")
                    yield Button("2G GSM (9.6k)", id="spd-gsm", classes="spd-btn spd-active")
                    yield Button("Ultra-Low (2.4k)", id="spd-sat", classes="spd-btn")
                    yield Button("Offline (0k)", id="spd-off", classes="spd-btn")

                with Horizontal(id="demo-split"):
                    with Vertical(id="demo-left", classes="demo-pane"):
                        with Horizontal(classes="pane-header"):
                            yield Static("SEALITE GOPHER + AI (TLS 1.3)", classes="pane-title")
                            yield Static("● READY", id="gopher-light", classes="pane-light light-idle")
                        yield Static("[bold #39ff14]Awaiting race...[/]", id="gopher-stats", classes="pane-stats")
                        with VerticalScroll(classes="pane-scroll"):
                            yield Static("[bold #39ff14]Gopher output will print here.[/]", id="gopher-body")

                    with Vertical(id="demo-right", classes="demo-pane"):
                        with Horizontal(classes="pane-header"):
                            yield Static("NORMAL HTTPS + WEB", classes="pane-title")
                            yield Static("● READY", id="https-light", classes="pane-light light-idle")
                        yield Static("[bold #39ff14]Awaiting race...[/]", id="https-stats", classes="pane-stats")
                        with VerticalScroll(classes="pane-scroll"):
                            yield Static("[bold #39ff14]HTTPS comparison output will print here.[/]", id="https-body")

            # 3. BOTTOM MENU BAR
            with Vertical(id="bottom-menu"):
                with Horizontal(id="menu-tabs"):
                    yield Button("F1:GOPHER MENU", id="tab-gopher", classes="tab-btn tab-active")
                    yield Button("F2:OFFLINE PACKS", id="tab-packages", classes="tab-btn")
                    yield Button("F3:OFFLINE CACHE", id="tab-cache", classes="tab-btn")
                    yield Button("F4:DEMO RACE", id="tab-demo", classes="tab-btn")
                yield OptionList(id="menu-list")

    def on_mount(self) -> None:
        self.query_one("#display-scroll").border_title = " OUTPUT "
        self.query_one("#side-panel").border_title = " TELEMETRY "
        self.query_one("#demo-left").border_title = " SEALITE GOPHER "
        self.query_one("#demo-right").border_title = " HTTPS WEB "
        self.query_one("#bottom-menu").border_title = " MENU "

        init_cache()
        self.load_gopher_menu("/")
        self.measure_internet_speed()
        self.probe_server_health()
        self.set_interval(4.0, self.probe_server_health)
        self.set_interval(0.15, self._tick_crt_effects)

    def _tick_crt_effects(self) -> None:
        self._tick += 1
        if self.is_fetching:
            spin = SPINNER_FRAMES[self._tick % len(SPINNER_FRAMES)]
            self._set_light("status-badge", f"◌ XMIT {spin}", "light-blue")

    # ---------- SERIAL BAUD-RATE PRINTING & SIGNAL GRIT ----------
    def _stream_serial_output(
        self,
        widget_id: str,
        body_text: str,
        is_guard_valid,
        prefix_markup: str = "",
        suffix_markup: str = "",
        show_carrier_grit: bool = False,
        grit_banner: str = "",
    ) -> None:
        """Print text in uneven serial baud chunks with optional CRT carrier-loss static."""
        if show_carrier_grit:
            for step in range(3):
                if not is_guard_valid():
                    return
                static_bar = make_grit_line(46)
                frame = (
                    f"[bold #ff6b4a]{static_bar}[/]\n"
                    f"[bold #ffe64d]!! {grit_banner or 'NO CARRIER — FAILOVER TO LOCAL CACHE'} !![/]\n"
                    f"[#246b24]{make_grit_line(46)}[/]"
                )
                if step == 2:
                    frame = (
                        f"[bold #ffe64d]▒░▓ {grit_banner or 'LOCAL SQLITE FTS5 CACHE MOUNTED'} ▓░▒[/]\n"
                        f"[bold #e6ffe6]SYNCING SERIAL BUFFER...[/]"
                    )
                self.call_from_thread(self._set_text, widget_id, frame)
                time.sleep(0.14)
        else:
            if not is_guard_valid():
                return
            self.call_from_thread(
                self._set_text,
                widget_id,
                f"[bold #e6ffe6]CARRIER LOCKED — RECEIVING SERIAL STREAM...[/]\n"
                f"[#246b24]{make_grit_line(34)}[/]",
            )
            time.sleep(0.08)

        total = len(body_text)
        min_chunk = max(6, total // 48)
        max_chunk = max(16, total // 24)

        pos = 0
        while pos < total:
            if not is_guard_valid():
                return
            step = random.randint(min_chunk, max_chunk)
            pos = min(total, pos + step)
            rendered = f"{prefix_markup}[bold #39ff14]{escape(body_text[:pos])}[/][bold #e6ffe6]█[/]"
            self.call_from_thread(self._set_text, widget_id, rendered)
            delay = random.uniform(0.012, 0.030)
            if pos < total and body_text[pos - 1] == "\n":
                delay += 0.025
            time.sleep(delay)

        if is_guard_valid():
            self.call_from_thread(
                self._set_text,
                widget_id,
                f"{prefix_markup}[bold #39ff14]{escape(body_text)}[/]{suffix_markup}",
            )

    # ---------- UI HELPERS ----------
    def _set_light(self, widget_id: str, text: str, cls: str) -> None:
        w = self.query_one(f"#{widget_id}", Static)
        w.update(text)
        w.set_classes(f"pane-light {cls}" if widget_id != "status-badge" else cls)

    def _set_text(self, widget_id: str, text: str) -> None:
        self.query_one(f"#{widget_id}", Static).update(text)

    def _switch_mode(self, demo_mode: bool, active_tab: str) -> None:
        self.active_tab = active_tab
        for tid in ("tab-gopher", "tab-packages", "tab-cache", "tab-demo"):
            btn = self.query_one(f"#{tid}", Button)
            btn.set_classes("tab-btn tab-active" if tid == active_tab else "tab-btn")

        if not demo_mode:
            self.race_id += 1

        self.query_one("#normal-view").display = not demo_mode
        self.query_one("#demo-view").display = demo_mode
        self.query_one("#menu-list").display = not demo_mode

    def _populate_menu(self, entries: list[tuple[str, str]]) -> None:
        menu = self.query_one("#menu-list", OptionList)
        menu.clear_options()
        self.menu_selectors = []
        for idx, (label, selector) in enumerate(entries, start=1):
            formatted = f"{idx:>2}> {label}" if selector else label
            menu.add_option(Option(escape(formatted)))
            self.menu_selectors.append(selector)

    # ---------- KEYBOARD ACTIONS ----------
    def action_open_gopher(self) -> None:
        self.on_tab_gopher()

    def action_open_packages(self) -> None:
        self.on_tab_packages()

    def action_open_cache(self) -> None:
        self.on_tab_cache()

    def action_open_demo(self) -> None:
        self.on_tab_demo()

    def action_clear_cache(self) -> None:
        self._do_clear_cache()

    def _do_clear_cache(self) -> None:
        removed = clear_live_cache()
        self._set_text(
            "cache-note",
            f"[bold #ffe64d]Cleared {removed} live entry(s).\nVerified packs preserved.[/]",
        )
        if self.active_tab == "tab-cache":
            self.on_tab_cache()

    # ---------- SHARED TLS + SERVER PROBE ----------
    def _tls_request(self, selector: str, force_refresh: bool = False) -> tuple[str, bool, str, str]:
        """
        Returns: (payload, is_online, matched_selector, source_type)
        For verified offline packs, serves curated local text directly to guarantee zero hallucination.
        """
        if is_verified_selector(selector):
            cached, found, matched_sel, src_type = search_offline_cache(selector)
            if found and src_type == "verified_pack":
                return cached, False, matched_sel, "verified_pack"

        # Repeated query: serve the saved answer instead of calling the server (and Gemini) again.
        if not force_refresh and selector.lower().startswith("/ask "):
            hit = get_exact_live_cache(selector)
            if hit:
                return hit[0], True, hit[1], "live_cache"

        try:
            context = ssl.create_default_context(cafile=CERT_FILE)
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            with socket.create_connection((SERVER_HOST, SERVER_PORT), timeout=25.0) as raw:
                with context.wrap_socket(raw, server_hostname="localhost") as tls_sock:
                    tls_sock.sendall(f"{selector}\r\n".encode("utf-8"))
                    chunks = []
                    while True:
                        chunk = tls_sock.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    response = b"".join(chunks).decode("utf-8", errors="ignore")
                    if not response.strip():
                        raise OSError("Empty response")
                    save_to_cache(selector, response)
                    return response, True, selector, "live_ai"
        except (OSError, ssl.SSLError):
            cached, found, matched_sel, src_type = search_offline_cache(selector)
            return cached, False, matched_sel, (src_type if found else "none")

    @work(thread=True, exclusive=True, group="health")
    def probe_server_health(self) -> None:
        if self.is_fetching:
            return
        online = False
        try:
            context = ssl.create_default_context(cafile=CERT_FILE)
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            with socket.create_connection((SERVER_HOST, SERVER_PORT), timeout=2.0) as raw:
                with context.wrap_socket(raw, server_hostname="localhost") as tls_sock:
                    tls_sock.sendall(b"/ping\r\n")
                    online = tls_sock.recv(64).startswith(b"PONG")
        except (OSError, ssl.SSLError):
            online = False

        if not self.is_fetching:
            self.call_from_thread(
                self._set_light,
                "status-badge",
                "● ONLINE" if online else "● OFFLINE",
                "light-green" if online else "light-red",
            )

    @work(thread=True, exclusive=True, group="speed")
    def measure_internet_speed(self) -> None:
        url = "https://speed.cloudflare.com/__down?bytes=50000"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SeaLite/1.0"})
            start = time.perf_counter()
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = resp.read()
            elapsed = max(time.perf_counter() - start, 0.001)
            kbps = (len(data) * 8) / (elapsed * 1000)
            if kbps >= 1000:
                text = f"[bold #e6ffe6]{kbps / 1000:.2f} Mbps[/] [bold #39ff14]({kbps:,.0f} kbps)[/]"
            else:
                text = f"[bold #ffe64d]{kbps:,.1f} kbps[/] [bold #39ff14](2G/LOW)[/]"
        except Exception:
            text = "[bold #ff6b4a]0.0 kbps[/] [bold #39ff14](OFFLINE)[/]"

        self.call_from_thread(self._set_text, "speed-value", text)

    # ---------- NORMAL MODE WORKERS ----------
    def _apply_menu_load(self, entries: list[tuple[str, str]], is_online: bool) -> None:
        self._populate_menu(entries)
        if not self.is_fetching:
            self._set_light(
                "status-badge",
                "● ONLINE" if is_online else "● OFFLINE",
                "light-green" if is_online else "light-red",
            )

    @work(thread=True, exclusive=True, group="menu")
    def load_gopher_menu(self, selector: str) -> None:
        raw, is_online, _, _ = self._tls_request(selector)
        lines = [line for line in raw.splitlines() if line.strip() and line.strip() != "."]
        entries: list[tuple[str, str]] = []
        for line in lines:
            if line.count("\t") >= 3:
                parts = line.split("\t")
                item_type = line[0]
                label = parts[0][1:]
                if item_type in ("0", "1"):
                    prefix = "▸ " if item_type == "1" else "• "
                    entries.append((f"{prefix}{label}", parts[1]))
        if selector != "/":
            entries.append(("↩ Back to Root Menu", "/"))
        if not entries:
            entries = [("(Server offline — press F2 for 15 Verified Maritime Packs)", "")]

        self.call_from_thread(self._apply_menu_load, entries, is_online)

    def _show_normal_loading(self, clean_query: str) -> None:
        self._set_light("status-badge", "◌ XMIT |", "light-blue")
        self._set_text("query-header", f"[bold #e6ffe6]QUERY:[/] [bold #39ff14]{escape(clean_query)}[/]")
        self._set_text(
            "answer-view",
            f"[bold #e6ffe6]DIALING {SERVER_HOST}:{SERVER_PORT} (TLS 1.3) ... AWAITING CARRIER[/]",
        )
        self.query_one("#display-scroll", VerticalScroll).scroll_home(animate=False)

    def _show_normal_answer_meta(
        self, clean_query: str, is_online: bool, output_bytes: int, source_type: str
    ) -> None:
        if source_type == "verified_pack":
            source = "[bold #e6ffe6]VERIFIED MARITIME PACK[/]"
            mode_label = "[bold #e6ffe6]Verified Local Pack[/]"
        elif source_type == "live_cache":
            source = "[bold #ffe64d]CACHED AI (VERIFY)[/]"
            mode_label = "[bold #ffe64d]SQLite FTS5 (0 B)[/]"
        elif is_online:
            source = "[bold #ffe64d]LIVE AI SUMMARY (VERIFY)[/]"
            mode_label = "[bold #39ff14]TLS 1.3 (0 hdrs)[/]"
        else:
            source = "[bold #ff6b4a]NO OFFLINE MATCH[/]"
            mode_label = "[bold #ff6b4a]No Local Match[/]"

        self._set_light(
            "status-badge",
            "● ONLINE" if is_online else ("● VERIFIED" if source_type == "verified_pack" else "● OFFLINE"),
            "light-green" if (is_online or source_type == "verified_pack") else "light-red",
        )
        self._set_text(
            "query-header",
            f"[bold #e6ffe6]QUERY:[/] [bold #39ff14]{escape(clean_query)}[/]   [#1b521b]|[/]   {source}   [#1b521b]|[/]   [bold #e6ffe6]{output_bytes:,} B[/]",
        )
        self.query_one("#display-scroll", VerticalScroll).scroll_home(animate=False)

        t_gsm = (output_bytes * 8) / 9_600
        self._set_text(
            "bytes-view",
            f"[bold #66ff47]Output:[/] [bold #e6ffe6]{output_bytes:,} B[/]\n"
            f"[bold #66ff47]2G GSM:[/] [bold #e6ffe6]{t_gsm:.2f}s[/]\n"
            f"[bold #66ff47]Mode:  [/] {mode_label}\n"
            f"[#3a8f3a](F2: Packs | F4: Race)[/]",
        )

    @work(thread=True, exclusive=True, group="fetch")
    def fetch_query(self, selector: str) -> None:
        self.is_fetching = True
        self.print_seq += 1
        my_seq = self.print_seq
        clean_query = selector.replace("/ask ", "", 1)
        self.call_from_thread(self._show_normal_loading, clean_query)

        raw, is_online, matched_sel, source_type = self._tls_request(selector)
        self.is_fetching = False

        if my_seq != self.print_seq:
            return

        lines = [line for line in raw.splitlines() if line.strip() and line.strip() != "."]
        is_menu = bool(lines) and all(line.count("\t") >= 3 for line in lines)
        if is_menu:
            self.call_from_thread(self._switch_mode, False, "tab-gopher")
            self.call_from_thread(self.load_gopher_menu, selector)
            return

        body_text = "\n".join(lines) if lines else "No response."
        output_bytes = len(body_text.encode("utf-8"))
        self.call_from_thread(self._show_normal_answer_meta, clean_query, is_online, output_bytes, source_type)

        prefix = ""
        suffix = ""
        if source_type == "verified_pack":
            if matched_sel and matched_sel.lower() != selector.lower():
                matched_title = matched_sel.replace("/ask ", "", 1).title()
                prefix = f"[bold #e6ffe6]VERIFIED OFFLINE PACK MATCH: {escape(matched_title)}[/]\n\n"
        elif not is_online and source_type == "live_cache":
            matched_title = matched_sel.replace("/ask ", "", 1).title()
            prefix = (
                f"[bold #ffe64d]▒░▓ OFFLINE FALLBACK — MATCHED CACHED QUERY: {escape(matched_title)} ▓░▒[/]\n\n"
            )
            suffix = "\n\n[bold #ffe64d]SAFETY NOTICE: AI-summarized cache. Confirm critical steps with MRCC / VHF Ch 16.[/]"
        elif is_online:
            if looks_truncated(body_text):
                suffix = (
                    "\n\n[bold #ff6b4a]! WARNING: Response may be truncated. "
                    "Verify critical safety instructions via F2:OFFLINE PACKS or VHF Ch 16.[/]"
                )
            else:
                suffix = (
                    "\n\n[#66ff47]SAFETY NOTE: Compressed live AI summary — cross-check life-safety actions with MRCC / official guides.[/]"
                )

        self._stream_serial_output(
            widget_id="answer-view",
            body_text=body_text,
            is_guard_valid=lambda: my_seq == self.print_seq,
            prefix_markup=prefix,
            suffix_markup=suffix,
            show_carrier_grit=(not is_online and source_type != "verified_pack"),
            grit_banner="CARRIER LOST — CHECKING LOCAL MARITIME CACHE",
        )

    # ---------- SPLIT-SCREEN DEMO RACE WORKERS ----------
    def _start_demo_race(self, query: str) -> None:
        self.race_id += 1
        current_race = self.race_id
        speed_label, bps = SPEED_PROFILES[self.active_speed_id]

        self._set_light("gopher-light", "◌ SENDING", "light-blue")
        self._set_text("gopher-stats", f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]\n{make_bar(0, '#39ff14')}")
        self._set_text("gopher-body", f"[bold #e6ffe6]Dialing SeaLite TLS 1.3 for '{escape(query)}'…[/]")

        self._set_light("https-light", "◌ DIALING", "light-blue")
        self._set_text("https-stats", f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]\n{make_bar(0, '#ffe64d')}")
        self._set_text("https-body", f"[bold #e6ffe6]Fetching live HTTPS page for '{escape(query)}'…[/]")

        self.run_demo_gopher(query, speed_label, bps, current_race)
        self.run_demo_https(query, speed_label, bps, current_race)

    @work(thread=True, exclusive=True, group="demo_gopher")
    def run_demo_gopher(self, query: str, speed_label: str, bps: int | None, race_id: int) -> None:
        selector = f"/ask {query}"

        # Offline simulation -> test safety-hardened SQLite FTS5 cache resilience
        if bps == 0:
            cached, found, matched_sel, src_type = search_offline_cache(selector)
            lines = [line for line in cached.splitlines() if line.strip() and line.strip() != "."]
            body = "\n".join(lines)
            out_bytes = len(body.encode("utf-8"))
            if race_id != self.race_id:
                return
            if found:
                badge = "● VERIFIED PACK" if src_type == "verified_pack" else "● CACHE OK"
                matched_title = matched_sel.replace("/ask ", "", 1).title()
                self.call_from_thread(self._set_light, "gopher-light", badge, "light-green")
                self.call_from_thread(
                    self._set_text,
                    "gopher-stats",
                    f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  [bold #e6ffe6]{out_bytes:,} B[/] [bold #39ff14](0 B net)[/]\n"
                    f"{make_bar(100, '#39ff14')}",
                )
                self._stream_serial_output(
                    widget_id="gopher-body",
                    body_text=body,
                    is_guard_valid=lambda: race_id == self.race_id,
                    prefix_markup=f"[bold #ffe64d]▒░▓ LOCAL MATCH: {escape(matched_title)} (0 B NET) ▓░▒[/]\n\n",
                    show_carrier_grit=True,
                    grit_banner="OFFLINE LINK — MOUNTING VERIFIED MARITIME CACHE",
                )
            else:
                self.call_from_thread(self._set_light, "gopher-light", "● NO MATCH", "light-red")
                self.call_from_thread(
                    self._set_text,
                    "gopher-stats",
                    f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  No verified local match\n{make_bar(0, '#ff6b4a')}",
                )
                self.call_from_thread(
                    self._set_text,
                    "gopher-body",
                    f"[bold #ff6b4a]{make_grit_line(36)}\n{escape(body)}[/]",
                )
            return

        # Live TLS 1.3 Gopher fetch
        t0 = time.perf_counter()
        raw, is_online, matched_sel, src_type = self._tls_request(selector)
        lines = [line for line in raw.splitlines() if line.strip() and line.strip() != "."]
        body = "\n".join(lines) if lines else "No response."
        out_bytes = len(body.encode("utf-8"))

        if race_id != self.race_id:
            return

        if not is_online:
            badge = "● VERIFIED PACK" if src_type == "verified_pack" else "● FALLBACK"
            self.call_from_thread(self._set_light, "gopher-light", badge, "light-blue")
            self.call_from_thread(
                self._set_text,
                "gopher-stats",
                f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  Local: [bold #e6ffe6]{out_bytes:,} B[/]\n{make_bar(100, '#ffe64d')}",
            )
            self._stream_serial_output(
                widget_id="gopher-body",
                body_text=body,
                is_guard_valid=lambda: race_id == self.race_id,
                prefix_markup="[bold #ffe64d]▒░▓ LOCAL MARITIME SURVIVAL CACHE ▓░▒[/]\n\n",
                show_carrier_grit=(src_type != "verified_pack"),
                grit_banner="CARRIER LOST — FAILOVER TO LOCAL CACHE",
            )
            return

        # Accurate byte-rate transfer simulation over selected link speed
        if bps is not None:
            bytes_per_sec = bps / 8.0
            transfer_sec = out_bytes / bytes_per_sec
            start_sim = time.perf_counter()
            while True:
                if race_id != self.race_id:
                    return
                elapsed = time.perf_counter() - start_sim
                if elapsed >= DEMO_TIMEOUT_SEC and elapsed < transfer_sec:
                    sent = int(bytes_per_sec * elapsed)
                    pct = (sent / max(out_bytes, 1)) * 100
                    self.call_from_thread(self._set_light, "gopher-light", "● TIMEOUT", "light-red")
                    self.call_from_thread(
                        self._set_text,
                        "gopher-stats",
                        f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  {sent:,}/{out_bytes:,} B\n{make_bar(pct, '#ff6b4a')}",
                    )
                    self.call_from_thread(
                        self._set_text,
                        "gopher-body",
                        f"[bold #ff6b4a]{make_grit_line(36)}\nTRANSFER TIMED OUT.[/]",
                    )
                    return
                if elapsed >= transfer_sec:
                    break
                sent = int(bytes_per_sec * elapsed)
                pct = (sent / max(out_bytes, 1)) * 100
                self.call_from_thread(
                    self._set_text,
                    "gopher-stats",
                    f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  {sent:,}/{out_bytes:,} B ({elapsed:.1f}s)\n{make_bar(pct, '#e6ffe6')}",
                )
                time.sleep(0.1)
            display_time = transfer_sec
        else:
            display_time = time.perf_counter() - t0

        if race_id != self.race_id:
            return

        self.call_from_thread(self._set_light, "gopher-light", "● DELIVERED", "light-green")
        self.call_from_thread(
            self._set_text,
            "gopher-stats",
            f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  [bold #e6ffe6]{out_bytes:,} B[/] in [bold #e6ffe6]{display_time:.2f}s[/]\n"
            f"{make_bar(100, '#39ff14')}",
        )
        self._stream_serial_output(
            widget_id="gopher-body",
            body_text=body,
            is_guard_valid=lambda: race_id == self.race_id,
            show_carrier_grit=False,
        )

    @work(thread=True, exclusive=True, group="demo_https")
    def run_demo_https(self, query: str, speed_label: str, bps: int | None, race_id: int) -> None:
        if bps == 0:
            self.call_from_thread(self._set_light, "https-light", "● OFFLINE", "light-red")
            self.call_from_thread(
                self._set_text,
                "https-stats",
                f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  0 B received\n{make_bar(0, '#ff6b4a')}",
            )
            self.call_from_thread(
                self._set_text,
                "https-body",
                f"[bold #ff6b4a]{make_grit_line(36)}\nFAILED: NO CARRIER / OFFLINE.[/]\n\n"
                "[bold #39ff14]Normal HTTPS web search cannot function without an active connection and has no offline survival cache.[/]",
            )
            return

        encoded = urllib.parse.quote_plus(query)
        candidates = [
            (
                "Wikipedia HTTPS Search",
                f"https://en.wikipedia.org/w/index.php?search={encoded}",
                "SeaLiteDemo/1.0 (https://github.com/sealite)",
            ),
            (
                "DuckDuckGo HTML Search",
                f"https://html.duckduckgo.com/html/?q={encoded}",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SeaLiteDemo/1.0",
            ),
        ]

        source_name = ""
        header_bytes = 0
        body_bytes = 0
        t0 = time.perf_counter()
        for name, url, ua in candidates:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    h_bytes = sum(len(k) + len(v) + 4 for k, v in resp.getheaders())
                    b_bytes = len(resp.read())
                    if h_bytes + b_bytes >= 5_000:
                        source_name, header_bytes, body_bytes = name, h_bytes, b_bytes
                        break
            except Exception:
                continue

        if race_id != self.race_id:
            return

        total_https = header_bytes + body_bytes
        if total_https == 0:
            self.call_from_thread(self._set_light, "https-light", "● FAILED", "light-red")
            self.call_from_thread(
                self._set_text,
                "https-stats",
                f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  Connection error\n{make_bar(0, '#ff6b4a')}",
            )
            self.call_from_thread(
                self._set_text,
                "https-body",
                f"[bold #ff6b4a]{make_grit_line(36)}\nHTTPS REQUEST FAILED (OFFLINE OR BLOCKED).[/]",
            )
            return

        if bps is not None:
            bytes_per_sec = bps / 8.0
            needed_sec = total_https / bytes_per_sec
            start_sim = time.perf_counter()

            while True:
                if race_id != self.race_id:
                    return
                elapsed = time.perf_counter() - start_sim
                if elapsed >= DEMO_TIMEOUT_SEC and elapsed < needed_sec:
                    received = int(bytes_per_sec * elapsed)
                    pct = (received / total_https) * 100
                    self.call_from_thread(self._set_light, "https-light", "● TIMEOUT", "light-red")
                    self.call_from_thread(
                        self._set_text,
                        "https-stats",
                        f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  [bold #ff6b4a]{received:,} / {total_https:,} B[/]\n"
                        f"{make_bar(pct, '#ff6b4a')}",
                    )
                    self.call_from_thread(
                        self._set_text,
                        "https-body",
                        f"[bold #ff6b4a]{make_grit_line(36)}\nCONNECTION TIMED OUT AFTER {DEMO_TIMEOUT_SEC:.0f}s[/]\n\n"
                        f"[bold #39ff14]Source: {escape(source_name)}\n"
                        f"HTTP Headers: {header_bytes:,} B\n"
                        f"Raw HTML Only: {body_bytes:,} B[/]\n"
                        f"Total Required: [bold #ff6b4a]{total_https:,} B[/]\n"
                        f"Estimated Time on {speed_label}: [bold #ff6b4a]{needed_sec:.1f}s[/]\n\n"
                        "[bold #66ff47](Note: This counts HTML + headers only — real browsers also download CSS, JS, fonts, and images.)[/]",
                    )
                    return

                if elapsed >= needed_sec:
                    break

                received = int(bytes_per_sec * elapsed)
                pct = (received / total_https) * 100
                self.call_from_thread(
                    self._set_text,
                    "https-stats",
                    f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  {received:,}/{total_https:,} B ({elapsed:.1f}s)\n"
                    f"{make_bar(pct, '#ffe64d')}",
                )
                time.sleep(0.15)
            display_time = needed_sec
        else:
            display_time = time.perf_counter() - t0

        if race_id != self.race_id:
            return

        self.call_from_thread(self._set_light, "https-light", "● DELIVERED", "light-green")
        self.call_from_thread(
            self._set_text,
            "https-stats",
            f"[bold #66ff47]Link:[/] [bold #e6ffe6]{speed_label}[/]  [#1b521b]|[/]  [bold #ffe64d]{total_https:,} B[/] in [bold #e6ffe6]{display_time:.2f}s[/]\n"
            f"{make_bar(100, '#39ff14')}",
        )
        self.call_from_thread(
            self._set_text,
            "https-body",
            f"[bold #e6ffe6]HTTPS page loaded on fast link.[/]\n\n"
            f"[bold #39ff14]Source: {escape(source_name)}\n"
            f"HTTP Headers: {header_bytes:,} B\n"
            f"Raw HTML Body: {body_bytes:,} B[/]\n"
            f"Total Transferred: [bold #ffe64d]{total_https:,} B[/]\n\n"
            "[bold #66ff47]Switch speed above to 2G GPRS (40k) or 2G GSM (9.6k) to see HTTPS stall and time out while SeaLite Gopher finishes in under 1 second.[/]",
        )

    # ---------- EVENT HANDLERS ----------
    def _submit_normal(self) -> None:
        inp = self.query_one("#query-input", Input)
        query = inp.value.strip()
        inp.clear()
        if query:
            self.fetch_query(f"/ask {query}")

    def _submit_demo(self) -> None:
        inp = self.query_one("#demo-input", Input)
        query = inp.value.strip() or "IMD cyclone alert Bay of Bengal"
        self._start_demo_race(query)

    @on(Input.Submitted, "#query-input")
    def on_normal_submit(self) -> None:
        self._submit_normal()

    @on(Button.Pressed, "#ask-btn")
    def on_ask_click(self) -> None:
        self._submit_normal()

    @on(Input.Submitted, "#demo-input")
    def on_demo_submit(self) -> None:
        self._submit_demo()

    @on(Button.Pressed, "#demo-run-btn")
    def on_demo_run(self) -> None:
        self._submit_demo()

    @on(Button.Pressed, ".spd-btn")
    def on_speed_select(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id in SPEED_PROFILES:
            self.active_speed_id = btn_id
            for sid in SPEED_PROFILES:
                btn = self.query_one(f"#{sid}", Button)
                btn.set_classes("spd-btn spd-active" if sid == btn_id else "spd-btn")

    @on(Button.Pressed, "#speed-btn")
    def on_speed_refresh(self) -> None:
        self._set_text("speed-value", "[bold #39ff14]Measuring...[/]")
        self.measure_internet_speed()

    @on(Button.Pressed, "#clear-cache-btn")
    def on_clear_cache_click(self) -> None:
        self._do_clear_cache()

    @on(Button.Pressed, "#tab-gopher")
    def on_tab_gopher(self) -> None:
        self._switch_mode(False, "tab-gopher")
        self.load_gopher_menu("/")

    @on(Button.Pressed, "#tab-packages")
    def on_tab_packages(self) -> None:
        self._switch_mode(False, "tab-packages")
        packs = get_cached_entries(pack_only=True)
        if not packs:
            packs = [("(Run 'python seed_cache.py' to load 15 verified maritime packs)", "")]
        self._populate_menu([(f"✚ {label}", sel) for label, sel in packs])

    @on(Button.Pressed, "#tab-cache")
    def on_tab_cache(self) -> None:
        self._switch_mode(False, "tab-cache")
        cached = get_cached_entries(pack_only=False)
        if not cached:
            cached = [("(No live queries cached yet)", "")]
        self._populate_menu([(f"↺ {label}", sel) for label, sel in cached])

    @on(Button.Pressed, "#tab-demo")
    def on_tab_demo(self) -> None:
        self._switch_mode(True, "tab-demo")

    @on(OptionList.OptionSelected, "#menu-list")
    def on_menu_select(self, event: OptionList.OptionSelected) -> None:
        if 0 <= event.option_index < len(self.menu_selectors):
            target = self.menu_selectors[event.option_index]
            if not target:
                return
            if target in ("/", "/water"):
                self.load_gopher_menu(target)
            else:
                self.fetch_query(target)


if __name__ == "__main__":
    SeaLiteApp().run()