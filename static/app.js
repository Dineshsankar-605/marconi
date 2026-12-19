// Gemini 2G Search UI. ES2022 module, no build step, no third-party code.
// Server-provided text is only ever written with textContent / createTextNode.

const DEFAULT_PROFILE = "gsm_9k6";
const SEARCH_PREFIX = "gemini://localhost/search?";
const MAX_QUERY = 300;
const DEFAULT_HINT = "Press / to search, Enter to race, Esc to clear.";

const $ = (selector, root = document) => root.querySelector(selector);

// ---------------------------------------------------------------- formatting

const numberFmt = new Intl.NumberFormat("en-US");

export function formatBytes(n) {
  if (n == null || Number.isNaN(n)) return "–";
  if (n < 10_000) return `${numberFmt.format(Math.round(n))} B`;
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)} KB`;
  return `${(n / 1_000_000).toFixed(2)} MB`;
}

export function formatMs(ms) {
  if (ms == null || Number.isNaN(ms)) return "–";
  if (ms < 1000) return `${Math.max(0, Math.round(ms))} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function formatRatio(r) {
  return r >= 100 ? `${Math.round(r)}×` : `${r.toFixed(1)}×`;
}

// ---------------------------------------------------------------- API

export const api = {
  async health() {
    const res = await fetch("/api/health", { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  },

  // Returns { close }. After close() no handler fires again, so a cancelled race can
  // never leak late packets into the next one.
  race(query, profileId, handlers) {
    const url = `/api/race?q=${encodeURIComponent(query)}&profile=${encodeURIComponent(profileId)}`;
    const source = new EventSource(url);
    let closed = false;
    const close = () => {
      closed = true;
      source.close();
    };

    for (const name of ["start", "progress", "done", "summary"]) {
      source.addEventListener(name, (event) => {
        if (closed) return;
        const data = parseJson(event.data);
        if (!data) return;
        if (name === "summary") close();
        handlers[name]?.(data);
      });
    }
    // "error" carries both server-sent side errors (with data) and connection errors.
    source.addEventListener("error", (event) => {
      if (closed) return;
      const data = event.data ? parseJson(event.data) : null;
      if (data) {
        handlers.error?.(data);
        return;
      }
      // EventSource auto-reconnects; close it so a second race never starts by accident.
      close();
      handlers.connectionError?.();
    });
    return { close };
  },
};

function parseJson(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------- Gemtext rendering

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

export function renderGemtext(text, container, onSearch) {
  container.replaceChildren();
  const lines = String(text).replace(/\r\n/g, "\n").split("\n");
  let list = null;
  let preLines = null;
  let pre = null;

  const flushPre = () => {
    if (pre) pre.textContent = preLines.join("\n");
    pre = null;
    preLines = null;
  };

  for (const line of lines) {
    if (line.startsWith("```")) {
      if (pre) {
        flushPre();
      } else {
        list = null;
        pre = el("pre", "gem-pre");
        preLines = [];
        container.append(pre);
      }
      continue;
    }
    if (pre) {
      preLines.push(line);
      continue;
    }
    if (line.startsWith("> source:")) continue; // footer is shown as the source label
    if (line.startsWith("* ")) {
      if (!list) {
        list = el("ul");
        container.append(list);
      }
      list.append(el("li", null, line.slice(2)));
      continue;
    }
    list = null;
    if (line.startsWith("### ")) container.append(el("h5", "gem-h3", line.slice(4)));
    else if (line.startsWith("## ")) container.append(el("h4", "gem-h2", line.slice(3)));
    else if (line.startsWith("# ")) container.append(el("h3", "gem-h1", line.slice(2)));
    else if (line.startsWith("=>")) container.append(renderLink(line, onSearch));
    else if (line.startsWith(">")) container.append(el("blockquote", null, line.replace(/^>\s?/, "")));
    else if (line.trim() !== "") container.append(el("p", null, line));
  }
  flushPre();
  if (!container.childElementCount) container.append(el("p", "placeholder", "(empty answer)"));
}

function renderLink(line, onSearch) {
  const match = /^=>\s*(\S+)(?:\s+(.*))?$/.exec(line);
  const wrap = el("p");
  if (!match) {
    wrap.textContent = line;
    return wrap;
  }
  const url = match[1];
  const label = (match[2] || "").trim() || url;
  if (url.startsWith(SEARCH_PREFIX)) {
    let query = null;
    try {
      query = decodeURIComponent(url.slice(SEARCH_PREFIX.length));
    } catch {
      query = null;
    }
    if (query) {
      const button = el("button", "gem-link", label);
      button.type = "button";
      button.addEventListener("click", () => onSearch(query));
      wrap.append(button);
      return wrap;
    }
  }
  if (/^https:\/\//i.test(url)) {
    let parsed = null;
    try {
      parsed = new URL(url);
    } catch {
      parsed = null;
    }
    if (parsed && parsed.protocol === "https:") {
      const a = el("a", "gem-link", label);
      a.href = parsed.href;
      a.rel = "noopener noreferrer";
      a.target = "_blank";
      wrap.append(a);
      return wrap;
    }
  }
  wrap.className = "gem-link-text";
  wrap.textContent = label === url ? url : `${label} (${url})`;
  return wrap;
}

// Raw wire view: each line end gets a muted inline marker (CRLF or LF) after the text,
// so control characters never render as overlapping glyphs.
export function renderWire(raw, container) {
  container.replaceChildren();
  const text = String(raw);
  const ending = /\r\n|\n|\r/g;
  let last = 0;
  let match;
  while ((match = ending.exec(text)) !== null) {
    container.append(document.createTextNode(text.slice(last, match.index)));
    const crlf = match[0] === "\r\n";
    const mark = el("span", "eol", crlf ? "↵ CRLF" : "↵");
    mark.setAttribute("aria-hidden", "true");
    container.append(mark, document.createTextNode("\n"));
    last = ending.lastIndex;
  }
  if (last < text.length) container.append(document.createTextNode(text.slice(last)));
}

// ---------------------------------------------------------------- race view

const PHASE_LABELS = { handshake: "Handshake", waiting: "Waiting", receiving: "Receiving" };
const ERROR_LABELS = {
  timeout: "Timeout",
  no_carrier: "No carrier",
  fetch_failed: "Fetch failed",
  server_unavailable: "Server down",
  protocol_error: "Protocol error",
};
const SOURCE_LABELS = {
  seed_pack: "Preloaded",
  cache_hit: "Cache hit",
  live_ai: "Live AI",
  fallback_snippet: "Web snippets",
  offline_miss: "Not cached",
};
const SOURCE_CLASSES = {
  seed_pack: "is-hit",
  cache_hit: "is-hit",
  live_ai: "is-live",
  fallback_snippet: "is-muted",
  offline_miss: "is-muted",
};
const FACTS = ["f-headers", "f-body", "f-inflated", "f-encoding", "f-redirects", "f-page"];

function freshSide(barCls) {
  return {
    bytes: 0, total: null, phase: null, state: "idle", startedAt: null, firstByteAt: null,
    elapsed: null, ttfb: null, barCls, complete: false,
  };
}

class RaceView {
  constructor(onSearch) {
    this.onSearch = onSearch;
    this.cards = { https: $("#card-https"), gemini: $("#card-gemini") };
    this.sides = { https: freshSide("is-https"), gemini: freshSide("is-gemini") };
    this.view = "formatted";
    this.gemtext = null;
    this.wireText = null;
    this.lowerBound = false;
    this.frame = 0;
    this.ticking = false;
    this.copyTimer = 0;

    $("#view-formatted").addEventListener("click", () => this.setView("formatted"));
    $("#view-raw").addEventListener("click", () => this.setView("raw"));
    $("#copy").addEventListener("click", () => this.copy());
  }

  part(side, role) {
    return this.cards[side].querySelector(`[data-role="${role}"]`);
  }

  reset() {
    this.sides = { https: freshSide("is-https"), gemini: freshSide("is-gemini") };
    this.gemtext = null;
    this.wireText = null;
    this.lowerBound = false;
    for (const side of ["https", "gemini"]) this.setChip(side, "Starting", "is-active");

    this.setUrl("Connecting…", true);
    for (const role of FACTS) this.part("https", role).textContent = "–";
    this.part("https", "preview-note").textContent = "first 450 bytes";
    this.setPreview("Waiting for the first bytes…", true);

    this.setSource(null);
    this.part("gemini", "answer").replaceChildren(el("p", "placeholder", "Waiting for the Gemini server…"));
    const wire = this.part("gemini", "wire");
    wire.replaceChildren();
    wire.className = "wire";
    this.updateCopy();

    this.setSummaryValue("#sum-winner", "–", "is-empty");
    this.setSummaryValue("#sum-speedup", "–", "is-empty");
    this.setSummaryValue("#sum-https", "–", "is-empty");
    this.setSummaryValue("#sum-gemini", "–", "is-empty");
    this.setSummaryValue("#sum-saved", "–", "saved is-empty");
    this.schedule();
  }

  setChip(side, text, cls) {
    const chip = this.part(side, "chip");
    chip.textContent = text;
    chip.className = `chip ${cls || ""}`.trim();
  }

  setUrl(text, muted) {
    const url = this.part("https", "url");
    url.textContent = text;
    url.title = muted ? "" : text;
    url.className = muted ? "url is-muted" : "url";
  }

  setPreview(text, muted) {
    const preview = this.part("https", "preview");
    preview.textContent = text;
    preview.className = muted ? "wire preview is-muted" : "wire preview";
  }

  setSource(source) {
    const node = this.part("gemini", "source");
    node.textContent = source ? SOURCE_LABELS[source] || source : "–";
    node.className = `source ${source ? SOURCE_CLASSES[source] || "is-muted" : "is-muted"}`;
  }

  setSummaryValue(id, text, cls) {
    const node = $(id);
    node.textContent = text;
    const base = id === "#sum-winner" ? "summary-value" : "summary-value telemetry";
    node.className = `${base} ${cls || ""}`.trim();
  }

  setView(view) {
    this.view = view;
    $("#view-formatted").setAttribute("aria-pressed", String(view === "formatted"));
    $("#view-raw").setAttribute("aria-pressed", String(view === "raw"));
    this.part("gemini", "answer").hidden = view !== "formatted";
    this.part("gemini", "wire").hidden = view !== "raw";
    this.updateCopy();
  }

  copyText() {
    return this.view === "raw" ? this.wireText : this.gemtext;
  }

  updateCopy() {
    const button = $("#copy");
    button.disabled = this.copyText() == null;
    button.title = this.view === "raw" ? "Copy the raw Gemini response" : "Copy the Gemtext answer";
  }

  async copy() {
    const text = this.copyText();
    if (text == null) return;
    const button = $("#copy");
    let label = "Copied";
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      label = "Failed";
    }
    button.textContent = label;
    button.className = label === "Copied" ? "btn-small is-done" : "btn-small";
    clearTimeout(this.copyTimer);
    this.copyTimer = setTimeout(() => {
      button.textContent = "Copy";
      button.className = "btn-small";
    }, 1500);
  }

  start(data) {
    const s = this.sides[data.side];
    if (!s) return;
    s.state = "running";
    s.phase = "handshake";
    s.startedAt = performance.now() - (data.t_ms || 0);
    this.setChip(data.side, PHASE_LABELS.handshake, "is-active");
    if (data.side === "https") this.setUrl(`Fetching over ${data.profile.label}…`, true);
    this.startTicking();
  }

  progress(data) {
    const s = this.sides[data.side];
    if (!s || s.state !== "running") return;
    s.bytes = data.bytes;
    if (s.bytes > 0 && s.firstByteAt == null) s.firstByteAt = performance.now();
    if (data.total_bytes != null) s.total = data.total_bytes;
    if (data.phase && data.phase !== s.phase) {
      s.phase = data.phase;
      this.setChip(data.side, PHASE_LABELS[data.phase] || data.phase, "is-active");
    }
    this.schedule();
  }

  done(data) {
    const s = this.sides[data.side];
    if (!s) return;
    s.state = "done";
    s.bytes = data.bytes ?? s.bytes;
    s.elapsed = data.elapsed_ms;
    s.ttfb = data.ttfb_ms;
    if (data.side === "https") this.httpsDone(data);
    else this.geminiDone(data);
    this.schedule();
  }

  httpsDone(data) {
    const s = this.sides.https;
    s.complete = true;
    s.barCls = "is-done";
    this.setChip("https", `HTTP ${data.http_status}`, "is-neutral");
    this.setUrl(data.final_url || data.url, false);

    const encoding = data.content_encoding || "identity";
    const fact = (role, text, title) => {
      const node = this.part("https", role);
      node.textContent = text;
      node.title = title || "";
    };
    fact("f-headers", formatBytes(data.header_bytes));
    fact("f-body", `${formatBytes(data.body_bytes)}${data.truncated ? " (cut)" : ""}`,
      data.truncated ? "Stopped at the 2 MB cap" : "");
    fact("f-inflated", data.decompressed_bytes != null
      ? `${formatBytes(data.decompressed_bytes)}${data.decompressed_capped ? "+" : ""}`
      : encoding === "identity" ? "not compressed" : "n/a");
    fact("f-encoding", encoding);
    fact("f-redirects", `${data.redirects}${data.redirect_blocked ? " (blocked)" : ""}`,
      data.redirect_blocked ? "Redirect left the allowed hosts and was not followed" : "");
    const page = data.is_search_page ? "search results" : data.redirects > 0 ? "article (redirected)" : "article";
    fact("f-page", page);

    const note = this.part("https", "preview-note");
    if (data.html_preview) {
      this.setPreview(data.html_preview, false);
      note.textContent = encoding === "identity" ? "first 450 bytes" : `first 450 bytes, ${encoding}-decoded`;
    } else {
      this.setPreview(`Body sent as ${encoding}, which this demo can't decode. Only wire bytes are counted.`, true);
      note.textContent = "not decodable";
    }
  }

  geminiDone(data) {
    const s = this.sides.gemini;
    this.setSource(data.source);
    const answer = this.part("gemini", "answer");
    const ok = typeof data.status === "number" && data.status >= 20 && data.status < 30;
    if (ok && data.gemtext != null) {
      renderGemtext(data.gemtext, answer, this.onSearch);
      this.gemtext = data.gemtext;
      s.complete = true;
      s.barCls = "is-done";
      this.setChip("gemini", "Done", "is-neutral");
    } else if (data.source === "offline_miss") {
      answer.replaceChildren(el("p", "status-line", "Offline and not in the local cache. Try a showcase topic."));
      s.barCls = "is-error";
      this.setChip("gemini", "Not cached", "is-muted");
    } else {
      answer.replaceChildren(el("p", "status-line", `Gemini status ${data.status}: ${data.meta || ""}`));
      s.complete = true;
      s.barCls = "is-error";
      this.setChip("gemini", `Status ${data.status}`, "is-muted");
    }
    this.wireText = data.raw_wire ?? null;
    const wire = this.part("gemini", "wire");
    if (data.raw_wire != null) {
      renderWire(data.raw_wire, wire);
      wire.className = "wire";
    } else {
      wire.textContent = "No bytes crossed the wire: answered from the local cache.";
      wire.className = "wire is-muted";
    }
    this.updateCopy();
  }

  error(data) {
    const s = this.sides[data.side];
    if (!s) return;
    s.state = "error";
    s.bytes = data.bytes ?? s.bytes;
    s.elapsed = data.elapsed_ms;
    const label = ERROR_LABELS[data.reason] || "Error";
    if (data.side === "https") {
      s.barCls = "is-failed";
      this.setChip("https", label, "is-danger");
      if (data.reason === "no_carrier") {
        this.setUrl("Link offline. No request was sent.", true);
        this.part("https", "preview-note").textContent = "nothing received";
        this.setPreview("No carrier. HTTPS needs a live link, so nothing was downloaded.", true);
      } else {
        this.setUrl(data.message ? `${label}: ${data.message}` : label, true);
        this.setPreview(`${label} after ${formatBytes(s.bytes)}. The page never finished, so there is nothing to preview.`, true);
      }
    } else {
      s.barCls = "is-error";
      this.setChip("gemini", label, "is-muted");
      this.part("gemini", "answer").replaceChildren(el("p", "status-line", data.message || label));
    }
    this.schedule();
  }

  summary(data) {
    const h = this.sides.https;
    const g = this.sides.gemini;
    this.ticking = false;
    if (data.winner === "gemini") {
      this.setChip("gemini", "Won", "is-win");
      g.barCls = "is-win";
    } else if (data.winner === "https") {
      this.setChip("https", "Won", "is-neutral");
    }

    const winner = { gemini: "Gemini", https: "HTTPS" }[data.winner] || "No winner";
    this.setSummaryValue("#sum-winner", winner, data.winner === "gemini" ? "is-win" : data.winner === "none" ? "is-empty" : "");
    this.setSummaryValue("#sum-https", formatMs(data.https_ms), data.https_ms ? "" : "is-empty");
    this.setSummaryValue("#sum-gemini", formatMs(data.gemini_ms), data.gemini_ms == null ? "is-empty" : "");
    this.lowerBound = Boolean(data.data_saved_is_lower_bound);
    this.setSummaryValue("#sum-speedup", ...this.speedup(data));

    h.bytes = data.https_bytes ?? h.bytes;
    g.bytes = data.gemini_bytes ?? g.bytes;
    if (data.data_saved_pct == null) {
      this.setSummaryValue("#sum-saved", "n/a", "saved is-empty");
    } else {
      this.setSummaryValue("#sum-saved", `${this.lowerBound ? "≥ " : ""}${data.data_saved_pct.toFixed(1)}%`, "saved");
    }
    this.schedule();
  }

  speedup(data) {
    const h = this.sides.https;
    const hMs = data.https_ms;
    const gMs = data.gemini_ms;
    if (!hMs || !gMs || gMs <= 0 || hMs <= 0) return ["n/a", "is-empty"];
    if (data.winner === "gemini" && h.state === "done") return [`${formatRatio(hMs / gMs)} faster`, ""];
    if (data.winner === "gemini" && this.lowerBound) return [`≥ ${formatRatio(hMs / gMs)} faster`, ""];
    if (data.winner === "https") return [`HTTPS ${formatRatio(gMs / hMs)}`, ""];
    return ["n/a", "is-empty"];
  }

  stop() {
    this.ticking = false;
    let stopped = false;
    for (const side of ["https", "gemini"]) {
      const s = this.sides[side];
      if (s.state === "running" || s.state === "idle") {
        s.state = "stopped";
        s.barCls = "is-error";
        this.setChip(side, "Stopped", "is-muted");
        stopped = true;
      }
    }
    if (this.sides.gemini.state === "stopped") {
      this.part("gemini", "answer").replaceChildren(el("p", "status-line", "Stopped before the answer arrived."));
    }
    if (this.sides.https.state === "stopped") {
      this.setPreview("Stopped before the page finished.", true);
    }
    if (stopped) this.setSummaryValue("#sum-winner", "Stopped", "is-empty");
    this.schedule();
  }

  startTicking() {
    if (this.ticking) return;
    this.ticking = true;
    const tick = () => {
      if (!this.ticking) return;
      this.render();
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }

  schedule() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.render();
    });
  }

  render() {
    const now = performance.now();
    for (const side of ["https", "gemini"]) {
      const s = this.sides[side];
      const running = s.state === "running";
      const elapsed = s.elapsed ?? (running && s.startedAt != null ? now - s.startedAt : null);
      this.part(side, "bytes").textContent = formatBytes(s.bytes);
      this.part(side, "elapsed").textContent = formatMs(elapsed);
      this.part(side, "ttfb").textContent = formatMs(s.ttfb);
      this.part(side, "wire-time").textContent = formatMs(this.wireTime(s, elapsed, now));
      this.renderBar(side, s);
    }
    this.renderPayload();
  }

  // Time from the first byte to the last byte.
  wireTime(s, elapsed, now) {
    if (s.state === "running") return s.firstByteAt != null ? now - s.firstByteAt : null;
    if (elapsed == null || !s.bytes) return null;
    const ttfb = s.ttfb ?? (s.firstByteAt != null && s.startedAt != null ? s.firstByteAt - s.startedAt : null);
    return ttfb == null ? null : Math.max(0, elapsed - ttfb);
  }

  // Transfer completion: 0% to 100%. When the total size is unknown, show an
  // indeterminate sweep instead of inventing a percentage.
  renderBar(side, s) {
    const bar = this.part(side, "bar");
    const track = this.part(side, "track");
    let pct = 0;
    let indeterminate = false;
    if (s.complete) pct = 100;
    else if (s.total) pct = Math.min(100, (s.bytes / s.total) * 100);
    else if (s.state === "running") indeterminate = true;
    bar.className = `bar-fill ${s.barCls}${indeterminate ? " is-indeterminate" : ""}`;
    bar.style.width = indeterminate ? "" : `${pct}%`;
    if (indeterminate) track.removeAttribute("aria-valuenow");
    else track.setAttribute("aria-valuenow", String(Math.round(pct)));
  }

  renderPayload() {
    const hb = this.sides.https.bytes || 0;
    const gb = this.sides.gemini.bytes || 0;
    const scale = Math.max(hb, gb);
    const width = (n) => (n > 0 && scale > 0 ? `max(2px, ${(n / scale) * 100}%)` : "0");
    $("#pay-https-bar").style.width = width(hb);
    $("#pay-gemini-bar").style.width = width(gb);
    const started = this.sides.https.state !== "idle" || this.sides.gemini.state !== "idle";
    $("#pay-https").textContent = started ? `${this.lowerBound ? "≥ " : ""}${formatBytes(hb)}` : "–";
    $("#pay-gemini").textContent = started ? formatBytes(gb) : "–";
  }
}

// ---------------------------------------------------------------- app

function selectedProfile() {
  return $('input[name="profile"]:checked')?.value || DEFAULT_PROFILE;
}

function setHint(message, isError = false) {
  const hint = $("#form-hint");
  hint.textContent = message || DEFAULT_HINT;
  hint.title = message || "";
  hint.className = isError ? "hint is-error" : "hint";
}

function isTypingTarget(target) {
  if (!target || !target.tagName) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName.toLowerCase();
  if (tag === "textarea" || tag === "select") return true;
  return tag === "input" && !["radio", "checkbox", "button", "submit"].includes(target.type);
}

async function loadHealth(onSearch) {
  const box = $("#health");
  const dot = $("#health-dot");
  const text = $("#health-text");
  const tls = $("#health-tls");
  try {
    const health = await api.health();
    const up = Boolean(health.gemini_server?.up);
    const ai = Boolean(health.ai_enabled);
    dot.className = `dot ${up ? (ai ? "is-up" : "is-degraded") : "is-down"}`;
    text.textContent = up ? (ai ? "Server up" : "Server up, AI off") : "Server down";
    box.title = up && !ai
      ? "GEMINI_API_KEY is not set. Cached answers work; other questions return cleaned web snippets."
      : "";
    tls.textContent = up
      ? `${(health.gemini_server.tls_version || "TLS").replace("TLSv", "TLS ")} :${health.gemini_server.port}`
      : "";
    const chips = $("#pills");
    chips.replaceChildren();
    for (const item of health.showcase || []) {
      const chip = el("button", "chip-btn", item.label);
      chip.type = "button";
      chip.title = item.query;
      chip.addEventListener("click", () => onSearch(item.query));
      chips.append(chip);
    }
  } catch (err) {
    dot.className = "dot is-down";
    text.textContent = "API unreachable";
    tls.textContent = "";
    setHint(`Could not reach the API (${err.message}).`, true);
  }
}

function main() {
  const input = $("#q");
  const stopButton = $("#stop");
  let race = null;
  let lastQuery = null;
  let view = null;

  const finish = () => {
    race = null;
    stopButton.disabled = true;
  };

  const startRace = (raw) => {
    const query = String(raw || "").trim();
    if (!query) {
      setHint("Type a question first.", true);
      input.focus();
      return;
    }
    if (query.length > MAX_QUERY) {
      setHint(`Questions are limited to ${MAX_QUERY} characters.`, true);
      return;
    }
    if (!/[\p{L}\p{N}]/u.test(query)) {
      setHint("Include at least one letter or digit.", true);
      return;
    }
    setHint("");
    input.value = query;
    race?.close();
    lastQuery = query;
    view.reset();
    stopButton.disabled = false;
    race = api.race(query, selectedProfile(), {
      start: (d) => view.start(d),
      progress: (d) => view.progress(d),
      done: (d) => view.done(d),
      error: (d) => view.error(d),
      summary: (d) => {
        view.summary(d);
        finish();
      },
      connectionError: () => {
        view.stop();
        finish();
        setHint("Race stream closed early. The server may be busy; try again.", true);
      },
    });
  };

  const stopRace = () => {
    if (!race) return;
    race.close();
    finish();
    view.stop();
    setHint("Race stopped.");
  };

  view = new RaceView(startRace);
  view.setView("formatted");

  $("#search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    startRace(input.value);
  });
  stopButton.addEventListener("click", stopRace);

  // A new link speed mid-race restarts the same question at that speed.
  $("#profiles").addEventListener("change", () => {
    if (race && lastQuery) startRace(lastQuery);
  });

  input.addEventListener("input", () => {
    if ($("#form-hint").className.includes("is-error")) setHint("");
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    if (input.value) {
      input.value = "";
      setHint("");
    } else {
      input.blur();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
    if (isTypingTarget(event.target)) return;
    event.preventDefault();
    input.focus();
    input.select();
  });

  loadHealth(startRace);
}

// The module is also imported by the Node test harness, which has no window.
if (typeof window !== "undefined") main();
