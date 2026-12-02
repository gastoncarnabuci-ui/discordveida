function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function serializeJsonForScriptTag(value) {
  return JSON.stringify(value)
    .replaceAll("<", "\\u003c")
    .replaceAll(">", "\\u003e")
    .replaceAll("&", "\\u0026");
}

export function renderVoiceDiagnosticsPage({
  commands = [],
  envStatus = [],
  runtimeConfig = [],
  initialBotStatus = null,
} = {}) {
  const initialConfig = serializeJsonForScriptTag({
    commands,
    envStatus,
    runtimeConfig,
    initialBotStatus,
  });

  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>V.E.I.D.A · Voice Diagnostics</title>
    <meta name="description" content="Voice diagnostic inspector for DAVE E2EE decryption status, raw packet windows, and PCM audio logs." />
    <link rel="preconnect" href="https://fonts.googleapis.com" />
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
    <link
      href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap"
      rel="stylesheet"
    />
    <style>
      :root {
        --bg-canvas: #f8fafc;
        --bg-surface: #ffffff;
        --bg-subtle: #f1f5f9;
        --border-hairline: #e2e8f0;
        --border-strong: #cbd5e1;
        --text-primary: #0f172a;
        --text-secondary: #475569;
        --text-muted: #64748b;
        --accent: #2563eb;
        --accent-hover: #1d4ed8;
        --accent-soft: #eff6ff;
        --nominal: #15803d;
        --nominal-bg: #f0fdf4;
        --nominal-border: #bbf7d0;
        --warning: #b45309;
        --warning-bg: #fffbeb;
        --warning-border: #fde68a;
        --alert: #b91c1c;
        --alert-bg: #fef2f2;
        --alert-border: #fecaca;
        --font-sans: "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
      }

      *,
      *::before,
      *::after {
        box-sizing: border-box;
      }

      html,
      body {
        margin: 0;
        padding: 0;
        background: var(--bg-canvas);
        color: var(--text-primary);
        font-family: var(--font-sans);
        font-size: 14px;
        line-height: 1.5;
        -webkit-font-smoothing: antialiased;
      }

      button,
      input,
      textarea {
        font: inherit;
      }

      :focus-visible {
        outline: 2px solid var(--accent);
        outline-offset: 2px;
      }

      .app-shell {
        display: flex;
        min-height: 100vh;
        width: 100%;
      }

      .sidebar {
        width: 248px;
        flex-shrink: 0;
        background: var(--bg-surface);
        border-right: 1px solid var(--border-hairline);
        padding: 20px 16px;
        display: flex;
        flex-direction: column;
        gap: 24px;
      }

      .brand-block {
        padding: 0 8px;
      }

      .brand-title {
        margin: 0;
        font-size: 16px;
        font-weight: 700;
        letter-spacing: -0.01em;
        color: var(--text-primary);
        white-space: nowrap;
      }

      .brand-subtitle {
        margin: 4px 0 0;
        font-size: 12px;
        color: var(--text-muted);
      }

      .nav-list {
        display: flex;
        flex-direction: column;
        gap: 4px;
      }

      .nav-item {
        display: flex;
        align-items: center;
        justify-content: space-between;
        width: 100%;
        min-height: 40px;
        padding: 8px 12px;
        border: 1px solid transparent;
        border-radius: 8px;
        background: transparent;
        color: var(--text-secondary);
        font-weight: 500;
        text-align: left;
        cursor: pointer;
        white-space: nowrap;
        transition: background-color 150ms ease, color 150ms ease, border-color 150ms ease;
      }

      .nav-item:hover {
        background: var(--bg-subtle);
        color: var(--text-primary);
      }

      .nav-item[aria-current="page"] {
        background: var(--accent-soft);
        color: var(--accent);
        border-color: #bfdbfe;
        font-weight: 600;
      }

      .nav-count {
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
        font-size: 12px;
        color: var(--text-muted);
      }

      .main-column {
        flex: 1;
        min-width: 0;
        display: flex;
        flex-direction: column;
      }

      .topbar {
        background: var(--bg-surface);
        border-bottom: 1px solid var(--border-hairline);
        padding: 12px 24px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 16px;
      }

      .breadcrumb {
        display: flex;
        align-items: center;
        gap: 8px;
        min-width: 0;
        font-size: 14px;
        color: var(--text-secondary);
      }

      .breadcrumb-strong {
        color: var(--text-primary);
        font-weight: 600;
        white-space: nowrap;
      }

      .topbar-actions {
        display: flex;
        align-items: center;
        gap: 10px;
        flex-shrink: 0;
      }

      .meta-inline {
        font-size: 12px;
        color: var(--text-muted);
        white-space: nowrap;
      }

      .mono-nums {
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
      }

      .btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-height: 40px;
        padding: 8px 16px;
        border-radius: 8px;
        border: 1px solid var(--border-strong);
        background: var(--bg-surface);
        color: var(--text-primary);
        font-size: 13px;
        font-weight: 600;
        cursor: pointer;
        white-space: nowrap;
        flex-shrink: 0;
        transition: background-color 150ms ease, border-color 150ms ease, color 150ms ease;
      }

      .btn:hover:not(:disabled) {
        background: var(--bg-subtle);
      }

      .btn:disabled {
        opacity: 0.6;
        cursor: not-allowed;
      }

      .btn-primary {
        background: var(--accent);
        border-color: var(--accent);
        color: #ffffff;
      }

      .btn-primary:hover:not(:disabled) {
        background: var(--accent-hover);
        border-color: var(--accent-hover);
      }

      .workspace {
        width: 100%;
        max-width: 1200px;
        margin: 0 auto;
        padding: 24px;
        display: flex;
        flex-direction: column;
        gap: 20px;
      }

      .panel {
        background: var(--bg-surface);
        border: 1px solid var(--border-hairline);
        border-radius: 10px;
        padding: 20px;
      }

      .status-banner {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 16px;
        padding: 18px 20px;
        border-radius: 10px;
        border: 1px solid var(--border-hairline);
        background: var(--bg-surface);
      }

      .status-banner[data-state="nominal"] {
        background: var(--nominal-bg);
        border-color: var(--nominal-border);
      }

      .status-banner[data-state="warning"] {
        background: var(--warning-bg);
        border-color: var(--warning-border);
      }

      .status-banner[data-state="alert"] {
        background: var(--alert-bg);
        border-color: var(--alert-border);
      }

      .status-title {
        margin: 0 0 4px;
        font-size: 18px;
        font-weight: 700;
        color: var(--text-primary);
      }

      .status-banner[data-state="nominal"] .status-title {
        color: var(--nominal);
      }

      .status-banner[data-state="warning"] .status-title {
        color: var(--warning);
      }

      .status-banner[data-state="alert"] .status-title {
        color: var(--alert);
      }

      .status-desc {
        margin: 0;
        color: var(--text-secondary);
        font-size: 14px;
      }

      .kpi-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 16px;
      }

      .kpi-cell {
        background: var(--bg-surface);
        border: 1px solid var(--border-hairline);
        border-radius: 10px;
        padding: 16px 18px;
      }

      .kpi-label {
        font-size: 12px;
        font-weight: 600;
        color: var(--text-muted);
        margin-bottom: 6px;
      }

      .kpi-value {
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
        font-size: 24px;
        font-weight: 700;
        color: var(--text-primary);
        line-height: 1.2;
      }

      .kpi-sub {
        margin-top: 6px;
        font-size: 12px;
        color: var(--text-secondary);
      }

      .section-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        margin-bottom: 14px;
      }

      .section-title {
        margin: 0;
        font-size: 16px;
        font-weight: 700;
        color: var(--text-primary);
      }

      .section-meta {
        font-size: 12px;
        color: var(--text-muted);
      }

      .kv-grid {
        display: grid;
        grid-template-columns: repeat(5, minmax(0, 1fr));
        gap: 12px 16px;
        padding-top: 8px;
        border-top: 1px solid var(--border-hairline);
      }

      .kv-item {
        padding: 6px 0;
      }

      .kv-label {
        font-size: 12px;
        color: var(--text-muted);
      }

      .kv-value {
        margin-top: 2px;
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
        font-size: 13px;
        font-weight: 600;
        color: var(--text-primary);
        word-break: break-word;
      }

      .state-text-nominal {
        color: var(--nominal);
      }

      .state-text-warning {
        color: var(--warning);
      }

      .state-text-alert {
        color: var(--alert);
      }

      .toolbar {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        flex-wrap: wrap;
        margin-bottom: 16px;
      }

      .segmented {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        padding: 4px;
        background: var(--bg-subtle);
        border-radius: 8px;
        flex-wrap: wrap;
      }

      .seg-btn {
        min-height: 36px;
        padding: 6px 12px;
        border: 0;
        border-radius: 6px;
        background: transparent;
        color: var(--text-secondary);
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        white-space: nowrap;
        transition: background-color 150ms ease, color 150ms ease;
      }

      .seg-btn[aria-pressed="true"] {
        background: var(--bg-surface);
        color: var(--text-primary);
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.06);
      }

      .search-input,
      .select-input {
        min-height: 40px;
        min-width: 180px;
        padding: 8px 12px;
        border: 1px solid var(--border-strong);
        border-radius: 8px;
        background: var(--bg-surface);
        color: var(--text-primary);
        font-size: 13px;
      }

      .search-input {
        min-width: 240px;
      }

      .table-wrap {
        width: 100%;
        overflow-x: auto;
      }

      table {
        width: 100%;
        border-collapse: collapse;
        font-size: 13px;
      }

      th {
        text-align: left;
        font-size: 12px;
        font-weight: 600;
        color: var(--text-muted);
        padding: 10px 12px;
        border-bottom: 1px solid var(--border-hairline);
        white-space: nowrap;
      }

      th.num,
      td.num {
        text-align: right;
        font-family: var(--font-mono);
        font-variant-numeric: tabular-nums;
      }

      td {
        padding: 10px 12px;
        border-bottom: 1px solid var(--border-hairline);
        color: var(--text-primary);
        vertical-align: middle;
      }

      tbody tr.clickable {
        cursor: pointer;
        transition: background-color 120ms ease;
      }

      tbody tr.clickable:hover {
        background: var(--bg-subtle);
      }

      tbody tr.selected {
        background: var(--accent-soft);
      }

      .detail-box {
        margin-top: 16px;
        padding-top: 14px;
        border-top: 1px solid var(--border-hairline);
      }

      .detail-pre {
        margin: 8px 0 0;
        padding: 12px;
        background: var(--bg-subtle);
        border-radius: 8px;
        font-family: var(--font-mono);
        font-size: 12px;
        line-height: 1.5;
        overflow-x: auto;
        white-space: pre-wrap;
        word-break: break-word;
      }

      .log-textarea {
        width: 100%;
        min-height: 200px;
        padding: 12px;
        border: 1px solid var(--border-strong);
        border-radius: 8px;
        background: var(--bg-surface);
        color: var(--text-primary);
        font-family: var(--font-mono);
        font-size: 12px;
        line-height: 1.5;
        resize: vertical;
      }

      .empty-state {
        text-align: left;
        padding: 28px 24px;
      }

      .empty-state h3 {
        margin: 0 0 6px;
        font-size: 16px;
        font-weight: 700;
      }

      .empty-state p {
        margin: 0 0 16px;
        color: var(--text-secondary);
        max-width: 68ch;
      }

      .actions-row {
        display: flex;
        align-items: center;
        gap: 10px;
        flex-wrap: wrap;
      }

      .feedback-line {
        margin-top: 10px;
        font-size: 13px;
        color: var(--text-secondary);
      }

      .skeleton-row {
        height: 40px;
        border-radius: 6px;
        background: var(--bg-subtle);
        margin-bottom: 8px;
      }

      .bot-status-dashboard {
        display: flex;
        flex-direction: column;
        gap: 20px;
      }

      .quota-list {
        display: flex;
        flex-direction: column;
        gap: 18px;
      }

      .quota-row {
        display: flex;
        flex-direction: column;
        gap: 8px;
        padding-bottom: 16px;
        border-bottom: 1px solid var(--border-hairline);
      }

      .quota-row:last-child {
        padding-bottom: 0;
        border-bottom: 0;
      }

      .quota-row-head {
        display: flex;
        align-items: baseline;
        justify-content: space-between;
        gap: 12px;
        flex-wrap: wrap;
      }

      .quota-model-title {
        font-size: 14px;
        font-weight: 600;
        color: var(--text-primary);
      }

      .quota-numbers {
        font-size: 12px;
        color: var(--text-secondary);
      }

      .quota-track {
        width: 100%;
        height: 8px;
        border-radius: 999px;
        background: var(--bg-subtle);
        overflow: hidden;
      }

      .quota-fill {
        height: 100%;
        border-radius: 999px;
        background: var(--nominal);
        transition: width 180ms ease;
      }

      .quota-fill[data-state="warning"] {
        background: var(--warning);
      }

      .quota-fill[data-state="alert"] {
        background: var(--alert);
      }

      @media (max-width: 1024px) {
        .kpi-grid {
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }
        .kv-grid {
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }
      }

      @media (max-width: 820px) {
        .app-shell {
          flex-direction: column;
        }
        .sidebar {
          width: 100%;
          border-right: 0;
          border-bottom: 1px solid var(--border-hairline);
          padding: 12px 16px;
          gap: 12px;
        }
        .nav-list {
          flex-direction: row;
          overflow-x: auto;
        }
        .nav-item {
          width: auto;
          min-height: 44px;
        }
        .topbar {
          padding: 12px 16px;
          flex-wrap: wrap;
        }
        .workspace {
          padding: 16px;
        }
        .kpi-grid {
          grid-template-columns: 1fr;
        }
      }

      @media (prefers-reduced-motion: reduce) {
        *,
        *::before,
        *::after {
          transition: none !important;
        }
      }
    </style>
  </head>
  <body>
    <div class="app-shell">
      <aside class="sidebar" aria-label="Primary navigation">
        <div class="brand-block">
          <p class="brand-title">V.E.I.D.A Voice Console</p>
          <p class="brand-subtitle">DAVE E2EE &amp; Audio Pipeline</p>
        </div>
        <nav class="nav-list" id="sidebar-nav">
          <button type="button" class="nav-item" data-view="status" aria-current="page">
            <span>Bot Status &amp; Quota</span>
          </button>
          <button type="button" class="nav-item" data-view="overview">
            <span>Overview &amp; Decryption</span>
          </button>
          <button type="button" class="nav-item" data-view="logs">
            <span>Packet Logs</span>
            <span class="nav-count" id="nav-log-count">0</span>
          </button>
          <button type="button" class="nav-item" data-view="import">
            <span>Import Logs</span>
          </button>
          <button type="button" class="nav-item" data-view="setup">
            <span>Bot Configuration</span>
          </button>
        </nav>
      </aside>

      <div class="main-column">
        <header class="topbar">
          <div class="breadcrumb">
            <span>V.E.I.D.A</span>
            <span aria-hidden="true">/</span>
            <span class="breadcrumb-strong" id="topbar-view-title">Voice Diagnostics</span>
            <span aria-hidden="true">·</span>
            <span class="meta-inline" id="topbar-source-label">Checking snapshot…</span>
          </div>
          <div class="topbar-actions">
            <button type="button" class="btn btn-primary" id="btn-refresh">Refresh Snapshot</button>
            <button type="button" class="btn" id="btn-clear-imported">Clear Data</button>
          </div>
        </header>

        <main class="workspace" id="workspace-root">
          <div class="panel" id="loading-panel">
            <div class="skeleton-row"></div>
            <div class="skeleton-row"></div>
            <div class="skeleton-row"></div>
          </div>
        </main>
      </div>
    </div>

    <script id="bot-config-json" type="application/json">${initialConfig}</script>
    <script type="module" src="/assets/bot_status_dashboard.js"></script>
    <script type="module">
      import { parseDiagnosticLogs, summarizeDiagnostics } from "/assets/voice_diagnostics_parser.mjs";

      const configEl = document.getElementById("bot-config-json");
      const botConfig = configEl ? JSON.parse(configEl.textContent || "{}") : { commands: [], envStatus: [] };

      const state = {
        activeView: "status",
        loading: true,
        error: "",
        sourceLabel: "Awaiting data",
        payload: {
          available: false,
          updated_at: null,
          decryption_status: null,
          streams: [],
          windows: [],
          events: [],
        },
        logFilter: "all",
        searchQuery: "",
        selectedEventIndex: null,
        importText: "",
        importFeedback: "",
      };

      function esc(val) {
        return String(val ?? "")
          .replaceAll("&", "&amp;")
          .replaceAll("<", "&lt;")
          .replaceAll(">", "&gt;")
          .replaceAll('"', "&quot;");
      }

      function fmtTime(iso) {
        if (!iso) return "—";
        const idx = iso.indexOf("T");
        return idx >= 0 ? iso.slice(idx + 1, idx + 13) : iso;
      }

      function statusClass(flag, invert = false) {
        const good = invert ? !flag : Boolean(flag);
        return good ? "state-text-nominal" : "state-text-alert";
      }

      async function fetchLiveSnapshot() {
        state.loading = true;
        state.error = "";
        render();
        try {
          const response = await fetch("/api/voice-diagnostics", { cache: "no-store" });
          if (!response.ok) {
            throw new Error("HTTP " + response.status);
          }
          const json = await response.json();
          state.payload = json;
          state.sourceLabel = json.available
            ? "Live Snapshot · " + fmtTime(json.updated_at)
            : "No Live Capture";
        } catch (err) {
          state.error = "Could not load /api/voice-diagnostics (" + (err?.message || "request failed") + ").";
          state.sourceLabel = "Snapshot Error";
        } finally {
          state.loading = false;
          render();
        }
      }

      async function clearData() {
        state.importText = "";
        state.importFeedback = "";
        state.selectedEventIndex = null;
        try {
          await fetch("/api/voice-diagnostics/clear", { method: "POST" });
        } catch {
          // Ignore server clear errors if running offline
        }
        state.payload = {
          available: false,
          updated_at: null,
          decryption_status: null,
          streams: [],
          windows: [],
          events: [],
        };
        state.sourceLabel = "Cleared";
        render();
      }

      function filteredEvents() {
        const events = Array.isArray(state.payload.events) ? state.payload.events : [];
        const query = state.searchQuery.trim().toLowerCase();
        return events.filter((ev) => {
          if (state.logFilter === "drops" && ev.category !== "dave_drop" && ev.level !== "WARNING") {
            return false;
          }
          if (state.logFilter === "valid" && !(ev.sink_valid_audio > 0 || String(ev.detail || "").includes("valid_audio=True"))) {
            return false;
          }
          if (state.logFilter === "windows" && ev.category !== "window") {
            return false;
          }
          if (state.logFilter === "state" && ev.category !== "dave_state") {
            return false;
          }
          if (query) {
            const haystack = [
              ev.timestamp,
              ev.category,
              ev.guild_id,
              ev.user_id,
              ev.stage,
              ev.verdict,
              ev.detail,
            ]
              .join(" ")
              .toLowerCase();
            return haystack.includes(query);
          }
          return true;
        });
      }

      function renderOverview(summary) {
        const hasAnyData =
          Boolean(state.payload.decryption_status) ||
          (state.payload.streams && state.payload.streams.length > 0) ||
          (state.payload.windows && state.payload.windows.length > 0) ||
          (state.payload.events && state.payload.events.length > 0);

        if (!hasAnyData) {
          return \`
            <section class="panel empty-state">
              <h3>No voice diagnostic data captured yet</h3>
              <p>
                Run the Python bot on Replit with <code>/escuchar</code> or <code>/probarvoz</code> to populate live
                telemetry, or paste console output containing <code>TEMP_VOICE_STATE</code>,
                <code>TEMP_VOICE_DIAG</code>, <code>TEMP_RAW_PACKET_WINDOW</code>, or <code>DIAG DAVE</code> lines.
              </p>
              <div class="actions-row">
                <button type="button" class="btn btn-primary" data-jump="import">Import Replit Console Logs</button>
                <button type="button" class="btn" data-action="refresh">Check Live Snapshot Again</button>
              </div>
            </section>
          \`;
        }

        const ds = state.payload.decryption_status;
        const dropEntries = Object.entries(summary.dropReasons);
        const dropBreakdown = dropEntries.length
          ? dropEntries.map(([k, v]) => k + ": " + v).join(" · ")
          : "No DAVE drops recorded";

        const latestWinText = summary.latestWindow
          ? summary.latestWindow.verdict
          : "No 30s window yet";
        const latestWinSub = summary.latestWindow
          ? summary.latestWindow.sink_packets + " pkts · " + summary.latestWindow.sink_pcm_bytes + " PCM B"
          : "Emitted every 30s during /escuchar";

        const daveGridHtml = ds
          ? \`
            <div class="kv-grid">
              <div class="kv-item">
                <div class="kv-label">Connection State</div>
                <div class="kv-value">\${esc(ds.conn_state)}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">DAVE Protocol</div>
                <div class="kv-value">v\${esc(ds.dave_protocol_version)}\${ds.dave_downgraded ? " (downgraded)" : ""}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Session Present</div>
                <div class="kv-value \${statusClass(ds.session_is_none, true)}">\${ds.session_is_none ? "session_is_none=True" : "Active Session"}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Inbound Decrypt Ready</div>
                <div class="kv-value \${statusClass(ds.session_ready)}">\${ds.session_ready ? "ready=True" : "ready=False"}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Outbound Encrypt Ready</div>
                <div class="kv-value \${statusClass(ds.session_can_encrypt)}">\${ds.session_can_encrypt ? "can_encrypt=True" : "can_encrypt=False"}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Session Status</div>
                <div class="kv-value">\${esc(ds.session_status || "—")}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">MLS Epoch</div>
                <div class="kv-value">\${esc(ds.session_epoch || "—")}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Pending Transitions</div>
                <div class="kv-value">\${ds.pending_transitions && ds.pending_transitions.length ? esc(JSON.stringify(ds.pending_transitions)) : "None"}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Recognized Voice Users</div>
                <div class="kv-value">\${esc(ds.connected_user_count)}</div>
              </div>
              <div class="kv-item">
                <div class="kv-label">Transport Secret Key</div>
                <div class="kv-value \${statusClass(ds.has_secret_key)}">\${ds.has_secret_key ? "Present" : "Missing"}</div>
              </div>
            </div>
          \`
          : \`<p class="meta-inline">No <code>TEMP_VOICE_STATE</code> snapshot recorded yet.</p>\`;

        const streamsRows = state.payload.streams.length
          ? state.payload.streams
              .map((s) => {
                const drops = Object.entries(s.dave_dropped_packets || {})
                  .map(([reason, cnt]) => reason + "=" + cnt)
                  .join(", ") || "0";
                return \`
                  <tr>
                    <td class="mono-nums">\${esc(s.guild_id || "—")}</td>
                    <td class="mono-nums">\${esc(s.user_id || "—")}</td>
                    <td class="num">\${esc(s.dave_decrypted_packets)}</td>
                    <td class="num">\${esc(drops)}</td>
                    <td class="num">\${esc(s.sink_packets_valid_audio)}</td>
                    <td class="num">\${esc(s.sink_packets_silent)}</td>
                    <td class="num">\${esc(s.sink_packets_invalid)}</td>
                    <td class="num">\${esc(s.last_peak_abs)}</td>
                    <td class="num">\${esc(Number(s.last_rms || 0).toFixed(2))}</td>
                  </tr>
                \`;
              })
              .join("")
          : \`<tr><td colspan="9" class="meta-inline">No per-user audio stream packets recorded yet.</td></tr>\`;

        const windowRows = state.payload.windows.length
          ? state.payload.windows
              .slice()
              .reverse()
              .slice(0, 10)
              .map((w) => {
                const verdictClass =
                  w.verdict === "stream_reached_sink"
                    ? "state-text-nominal"
                    : w.verdict === "dropped_before_sink_by_dave"
                      ? "state-text-alert"
                      : "state-text-warning";
                return \`
                  <tr>
                    <td class="mono-nums">\${esc(fmtTime(w.timestamp))}</td>
                    <td class="mono-nums">\${esc(w.window_s)}s\${w.final ? " (final)" : ""}</td>
                    <td class="num">\${esc(w.sink_packets)}</td>
                    <td class="num">\${esc(w.sink_pcm_bytes)}</td>
                    <td class="num">\${esc(w.raw_decrypted_payload_bytes)}</td>
                    <td class="num">\${esc(w.dave_decrypted_delta)}</td>
                    <td class="num">\${esc(w.dave_drops_delta)}</td>
                    <td class="\${verdictClass}">\${esc(w.verdict)}</td>
                  </tr>
                \`;
              })
              .join("")
          : \`<tr><td colspan="8" class="meta-inline">No 30-second raw packet window summaries recorded yet.</td></tr>\`;

        return \`
          <section class="status-banner" data-state="\${esc(summary.healthState)}">
            <div>
              <h2 class="status-title">\${esc(summary.healthLabel)}</h2>
              <p class="status-desc">\${esc(summary.healthSummary)}</p>
            </div>
            <div class="meta-inline mono-nums">\${ds ? "Event: " + esc(ds.event) : ""}</div>
          </section>

          <section class="kpi-grid">
            <div class="kpi-cell">
              <div class="kpi-label">DAVE Decrypted Packets</div>
              <div class="kpi-value">\${esc(summary.daveDecrypted)}</div>
              <div class="kpi-sub">Passthrough: <span class="mono-nums">\${esc(summary.davePassthrough)}</span></div>
            </div>
            <div class="kpi-cell">
              <div class="kpi-label">DAVE Decryption Drops</div>
              <div class="kpi-value \${summary.daveDrops > 0 ? "state-text-alert" : ""}">\${esc(summary.daveDrops)}</div>
              <div class="kpi-sub">\${esc(dropBreakdown)}</div>
            </div>
            <div class="kpi-cell">
              <div class="kpi-label">Sink Valid PCM Frames</div>
              <div class="kpi-value">\${esc(summary.sinkValidAudio)}</div>
              <div class="kpi-sub">Silent: <span class="mono-nums">\${esc(summary.sinkSilent)}</span> · Invalid: <span class="mono-nums">\${esc(summary.sinkInvalid)}</span></div>
            </div>
            <div class="kpi-cell">
              <div class="kpi-label">Latest 30s Window Verdict</div>
              <div class="kpi-value" style="font-size: 16px; line-height: 1.4;">\${esc(latestWinText)}</div>
              <div class="kpi-sub mono-nums">\${esc(latestWinSub)}</div>
            </div>
          </section>

          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">DAVE Session &amp; Decryption State Machine</h3>
              <span class="section-meta">\${ds && ds.timestamp ? "Updated " + esc(fmtTime(ds.timestamp)) : "Snapshot"}</span>
            </div>
            \${daveGridHtml}
          </section>

          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Per-User Audio Streams &amp; PCM Energy</h3>
              <span class="section-meta">\${state.payload.streams.length} stream(s)</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Guild</th>
                    <th>User</th>
                    <th class="num">DAVE Decrypted</th>
                    <th class="num">DAVE Drops</th>
                    <th class="num">Valid Audio</th>
                    <th class="num">Silent PCM</th>
                    <th class="num">Invalid PCM</th>
                    <th class="num">Last Peak</th>
                    <th class="num">Last RMS</th>
                  </tr>
                </thead>
                <tbody>\${streamsRows}</tbody>
              </table>
            </div>
          </section>

          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">30-Second Raw Packet Windows</h3>
              <span class="section-meta">Verifies decryption delivery into voice_input.py</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Window</th>
                    <th class="num">Sink Packets</th>
                    <th class="num">PCM Bytes</th>
                    <th class="num">Payload Bytes</th>
                    <th class="num">DAVE OK Δ</th>
                    <th class="num">DAVE Drop Δ</th>
                    <th>Verdict</th>
                  </tr>
                </thead>
                <tbody>\${windowRows}</tbody>
              </table>
            </div>
          </section>
        \`;
      }

      function renderPacketLogs() {
        const events = filteredEvents().slice().reverse();
        const selected =
          state.selectedEventIndex !== null && events[state.selectedEventIndex]
            ? events[state.selectedEventIndex]
            : null;

        const rowsHtml = events.length
          ? events
              .map((ev, index) => {
                const levelClass = ev.level === "WARNING" ? "state-text-alert" : "state-text-nominal";
                const rowClass = state.selectedEventIndex === index ? "clickable selected" : "clickable";
                return \`
                  <tr class="\${rowClass}" data-event-index="\${index}">
                    <td class="mono-nums">\${esc(fmtTime(ev.timestamp))}</td>
                    <td class="\${levelClass}">\${esc(ev.level || "INFO")}</td>
                    <td>\${esc(ev.category || "—")}</td>
                    <td class="mono-nums">\${esc(ev.user_id || "—")}</td>
                    <td class="mono-nums">\${esc(ev.stage || "—")}</td>
                    <td class="mono-nums">\${esc(ev.verdict || "—")}</td>
                    <td class="mono-nums">\${esc(ev.detail || "")}</td>
                  </tr>
                \`;
              })
              .join("")
          : \`<tr><td colspan="7" class="meta-inline">No diagnostic log events match the current filter.</td></tr>\`;

        return \`
          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Packet &amp; Decryption Event Log</h3>
              <span class="section-meta mono-nums">\${events.length} visible event(s)</span>
            </div>
            <div class="toolbar">
              <div class="segmented" role="group" aria-label="Filter diagnostic events">
                <button type="button" class="seg-btn" data-filter="all" aria-pressed="\${state.logFilter === "all"}">All Events</button>
                <button type="button" class="seg-btn" data-filter="drops" aria-pressed="\${state.logFilter === "drops"}">DAVE Drops &amp; Warnings</button>
                <button type="button" class="seg-btn" data-filter="valid" aria-pressed="\${state.logFilter === "valid"}">Valid Audio</button>
                <button type="button" class="seg-btn" data-filter="windows" aria-pressed="\${state.logFilter === "windows"}">30s Windows</button>
                <button type="button" class="seg-btn" data-filter="state" aria-pressed="\${state.logFilter === "state"}">State Transitions</button>
              </div>
              <div class="actions-row">
                <input
                  type="search"
                  class="search-input"
                  id="log-search-input"
                  placeholder="Filter by user ID, stage, reason..."
                  value="\${esc(state.searchQuery)}"
                />
                <button type="button" class="btn" id="btn-export-json">Export JSON</button>
              </div>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Level</th>
                    <th>Category</th>
                    <th>User</th>
                    <th>Stage</th>
                    <th>Verdict</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>\${rowsHtml}</tbody>
              </table>
            </div>
            \${
              selected
                ? \`
              <div class="detail-box">
                <div class="section-meta">Selected Event Payload</div>
                <pre class="detail-pre">\${esc(JSON.stringify(selected, null, 2))}</pre>
              </div>
            \`
                : ""
            }
          </section>
        \`;
      }

      function renderImportView() {
        return \`
          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Import Replit or Discord Console Logs</h3>
              <span class="section-meta">Supports TEMP_VOICE_STATE · TEMP_VOICE_DIAG · TEMP_RAW_PACKET_WINDOW · DIAG DAVE</span>
            </div>
            <p class="status-desc" style="margin-bottom: 14px;">
              Paste raw terminal output from your running Discord bot session or choose a downloaded <code>.log</code> / <code>.txt</code> file to inspect DAVE transitions, packet drops, and PCM audio levels.
            </p>
            <textarea
              id="import-log-textarea"
              class="log-textarea"
              placeholder="Paste lines containing TEMP_VOICE_STATE, TEMP_VOICE_DIAG, TEMP_RAW_PACKET_WINDOW, or DIAG DAVE..."
            >\${esc(state.importText)}</textarea>
            <div class="actions-row" style="margin-top: 12px;">
              <button type="button" class="btn btn-primary" id="btn-parse-logs">Parse Console Logs</button>
              <label class="btn" for="input-log-file">Upload Log File</label>
              <input id="input-log-file" type="file" accept=".log,.txt,text/plain" style="display: none;" />
              <button type="button" class="btn" id="btn-clear-textarea">Clear Input</button>
            </div>
            \${state.importFeedback ? \`<div class="feedback-line">\${esc(state.importFeedback)}</div>\` : ""}
          </section>
        \`;
      }

      function renderSetupView() {
        const commandRows = (botConfig.commands || [])
          .map(
            (cmd) => \`
            <tr>
              <td class="mono-nums"><code>\${esc(cmd.name)}</code></td>
              <td>\${esc(cmd.description)}</td>
            </tr>
          \`,
          )
          .join("");

        const envRows = (botConfig.envStatus || [])
          .map(([key, ok]) => {
            const cls = ok ? "state-text-nominal" : "state-text-warning";
            const label = ok ? "Configured" : "Not configured in this environment";
            return \`
              <tr>
                <td class="mono-nums"><code>\${esc(key)}</code></td>
                <td class="\${cls}">\${esc(label)}</td>
              </tr>
            \`;
          })
          .join("");

        const runtimeRows = (botConfig.runtimeConfig || [])
          .map(
            ([key, val]) => \`
              <tr>
                <td class="mono-nums"><code>\${esc(key)}</code></td>
                <td class="mono-nums">\${esc(val)}</td>
              </tr>
            \`,
          )
          .join("");

        return \`
          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Bot Commands</h3>
              <span class="section-meta">Python runtime: uv run --locked python -m discord_bot</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Command</th>
                    <th>Behavior</th>
                  </tr>
                </thead>
                <tbody>\${commandRows}</tbody>
              </table>
            </div>
          </section>
          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Free-Tier Models &amp; Interval Pacing</h3>
              <span class="section-meta">Non-secret environment configuration</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Setting</th>
                    <th>Active Value</th>
                  </tr>
                </thead>
                <tbody>\${runtimeRows}</tbody>
              </table>
            </div>
          </section>
          <section class="panel">
            <div class="section-header">
              <h3 class="section-title">Environment Secrets Status</h3>
              <span class="section-meta">Names only; values are never exposed</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Variable</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>\${envRows}</tbody>
              </table>
            </div>
          </section>
        \`;
      }

      let unmountReactBotStatus = null;

      function ensureBotStatusMounted() {
        const host = document.getElementById("bot-status-react-root");
        if (!host) return;
        if (typeof window.__VEIDA_MOUNT_BOT_STATUS__ === "function") {
          unmountReactBotStatus = window.__VEIDA_MOUNT_BOT_STATUS__(
            host,
            botConfig.initialBotStatus || null,
          );
        }
      }

      function unmountBotStatusIfNeeded() {
        if (typeof unmountReactBotStatus === "function") {
          unmountReactBotStatus();
          unmountReactBotStatus = null;
        }
      }

      function render() {
        const root = document.getElementById("workspace-root");
        const titleEl = document.getElementById("topbar-view-title");
        const sourceEl = document.getElementById("topbar-source-label");
        const countEl = document.getElementById("nav-log-count");

        if (sourceEl) sourceEl.textContent = state.sourceLabel;
        if (countEl) countEl.textContent = String((state.payload.events || []).length);

        const viewTitles = {
          status: "Bot Status & Quota",
          overview: "Overview & Decryption",
          logs: "Packet Logs",
          import: "Import Logs",
          setup: "Bot Configuration",
        };
        if (titleEl) titleEl.textContent = viewTitles[state.activeView] || "Voice Diagnostics";

        document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
          btn.setAttribute("aria-current", btn.dataset.view === state.activeView ? "page" : "false");
        });

        if (!root) return;
        if (state.activeView === "status") {
          if (!document.getElementById("bot-status-react-root")) {
            root.innerHTML = '<div id="bot-status-react-root"></div>';
          }
          ensureBotStatusMounted();
          return;
        }

        unmountBotStatusIfNeeded();

        if (state.loading) {
          root.innerHTML = \`
            <div class="panel">
              <div class="skeleton-row"></div>
              <div class="skeleton-row"></div>
              <div class="skeleton-row"></div>
            </div>
          \`;
          return;
        }

        const errorBanner = state.error
          ? \`<section class="status-banner" data-state="alert"><div><h2 class="status-title">Snapshot Unavailable</h2><p class="status-desc">\${esc(state.error)}</p></div></section>\`
          : "";

        const summary = summarizeDiagnostics(state.payload);
        let body = "";
        if (state.activeView === "overview") body = renderOverview(summary);
        else if (state.activeView === "logs") body = renderPacketLogs();
        else if (state.activeView === "import") body = renderImportView();
        else body = renderSetupView();

        root.innerHTML = errorBanner + body;
        wireDynamicHandlers();
      }

      function wireDynamicHandlers() {
        document.querySelectorAll("[data-jump]").forEach((el) => {
          el.addEventListener("click", () => {
            state.activeView = el.dataset.jump;
            render();
          });
        });
        document.querySelectorAll('[data-action="refresh"]').forEach((el) => {
          el.addEventListener("click", fetchLiveSnapshot);
        });
        document.querySelectorAll("[data-filter]").forEach((btn) => {
          btn.addEventListener("click", () => {
            state.logFilter = btn.dataset.filter;
            state.selectedEventIndex = null;
            render();
          });
        });
        const searchEl = document.getElementById("log-search-input");
        if (searchEl) {
          searchEl.addEventListener("input", (event) => {
            state.searchQuery = event.target.value;
            state.selectedEventIndex = null;
            render();
            const restored = document.getElementById("log-search-input");
            if (restored) {
              restored.focus();
              restored.setSelectionRange(restored.value.length, restored.value.length);
            }
          });
        }
        document.querySelectorAll("tr[data-event-index]").forEach((row) => {
          row.addEventListener("click", () => {
            const idx = Number.parseInt(row.dataset.eventIndex, 10);
            state.selectedEventIndex = state.selectedEventIndex === idx ? null : idx;
            render();
          });
        });
        const exportBtn = document.getElementById("btn-export-json");
        if (exportBtn) {
          exportBtn.addEventListener("click", () => {
            const blob = new Blob([JSON.stringify(state.payload, null, 2)], { type: "application/json" });
            const url = URL.createObjectURL(blob);
            const anchor = document.createElement("a");
            anchor.href = url;
            anchor.download = "voice-diagnostics.json";
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            URL.revokeObjectURL(url);
          });
        }
        const textarea = document.getElementById("import-log-textarea");
        if (textarea) {
          textarea.addEventListener("input", (event) => {
            state.importText = event.target.value;
          });
        }
        const parseBtn = document.getElementById("btn-parse-logs");
        if (parseBtn) {
          parseBtn.addEventListener("click", () => {
            const parsed = parseDiagnosticLogs(state.importText);
            if (!parsed.available) {
              state.importFeedback =
                "No recognized diagnostic lines found. Look for TEMP_VOICE_STATE, TEMP_VOICE_DIAG, TEMP_RAW_PACKET_WINDOW, or DIAG DAVE lines.";
              render();
              return;
            }
            state.payload = parsed;
            state.sourceLabel = "Imported Logs · " + parsed.matched_lines + " lines";
            state.importFeedback = "Parsed " + parsed.matched_lines + " diagnostic line(s).";
            state.selectedEventIndex = null;
            state.activeView = "overview";
            render();
          });
        }
        const fileInput = document.getElementById("input-log-file");
        if (fileInput) {
          fileInput.addEventListener("change", async (event) => {
            const file = event.target.files?.[0];
            if (!file) return;
            state.importText = await file.text();
            const parsed = parseDiagnosticLogs(state.importText);
            if (!parsed.available) {
              state.importFeedback = "Uploaded file had no recognized diagnostic log lines.";
              render();
              return;
            }
            state.payload = parsed;
            state.sourceLabel = "File: " + file.name + " · " + parsed.matched_lines + " lines";
            state.importFeedback = "Loaded " + parsed.matched_lines + " diagnostic line(s) from " + file.name + ".";
            state.selectedEventIndex = null;
            state.activeView = "overview";
            render();
          });
        }
        const clearInputBtn = document.getElementById("btn-clear-textarea");
        if (clearInputBtn) {
          clearInputBtn.addEventListener("click", () => {
            state.importText = "";
            state.importFeedback = "";
            render();
          });
        }
      }

      window.addEventListener("veida:bot-status-ready", () => {
        if (state.activeView === "status") {
          ensureBotStatusMounted();
        }
      });

      document.querySelectorAll("#sidebar-nav .nav-item").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.activeView = btn.dataset.view;
          render();
        });
      });
      document.getElementById("btn-refresh")?.addEventListener("click", () => {
        fetchLiveSnapshot();
        window.dispatchEvent(new CustomEvent("veida:refresh-status"));
      });
      document.getElementById("btn-clear-imported")?.addEventListener("click", clearData);

      render();
      fetchLiveSnapshot();
    </script>
  </body>
</html>`;
}
