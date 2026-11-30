import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

export interface BotConnectionStatus {
  status: "voice_active" | "process_online" | "offline" | string;
  label: string;
  processRunning: boolean;
  pid: number | null;
  voiceConnected: boolean;
  voiceListening: boolean;
  connState: string;
  guildId: number | string | null;
  channelId: number | string | null;
  daveReady: boolean;
  daveCanEncrypt: boolean;
  daveProtocolVersion: number | null;
  daveEpoch: string | null;
  connectedUsers: number;
  hasSecretKey: boolean;
  hasWs: boolean;
  lastUpdatedAt: string | null;
}

export interface ModelQuotaBucket {
  model: string;
  fallbackModel: string;
  voice?: string;
  used: number;
  limit: number;
  remaining: number;
  utilizationPct: number;
}

export interface BotDailyQuota {
  dateLA: string;
  timezone: string;
  quotaFilePresent: boolean;
  text: ModelQuotaBucket;
  tts: ModelQuotaBucket;
}

export interface BotRateLimits {
  textRpmLimit: number;
  ttsRpmLimit: number;
  textIntervalSeconds: number;
  ttsIntervalSeconds: number;
  reactionRpmLimit: number;
  reactionCooldownSeconds: number;
}

export interface BotEnvConfig {
  textModel: string;
  textFallbackModel: string;
  ttsModel: string;
  ttsFallbackModel: string;
  ttsVoice: string;
  reactionProvider: string;
  ttsCacheEnabled: boolean;
  voicePriorityPauseReactions: boolean;
}

export interface BotCredentialsStatus {
  discordBotToken: boolean;
  geminiApiKey: boolean;
  geminiReactionsApiKey: boolean;
}

export interface BotStatusSnapshot {
  fetchedAt: string;
  connection: BotConnectionStatus;
  dailyQuota: BotDailyQuota;
  rateLimits: BotRateLimits;
  envConfig: BotEnvConfig;
  credentials: BotCredentialsStatus;
}

export interface BotStatusDashboardProps {
  initialData?: BotStatusSnapshot | null;
  endpoint?: string;
  pollIntervalMs?: number;
}

type ConfigFilter = "all" | "limits" | "models" | "credentials";

function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const idx = iso.indexOf("T");
  return idx >= 0 ? iso.slice(idx + 1, idx + 13) : iso;
}

function getQuotaState(bucket: ModelQuotaBucket): {
  bannerState: "nominal" | "warning" | "alert";
  label: string;
  textClass: string;
} {
  if (bucket.remaining <= 0) {
    return { bannerState: "alert", label: "Exhausted", textClass: "state-text-alert" };
  }
  if (bucket.utilizationPct >= 75) {
    return { bannerState: "warning", label: "Near Limit", textClass: "state-text-warning" };
  }
  return { bannerState: "nominal", label: "Available", textClass: "state-text-nominal" };
}

export interface InsultLogEntry {
  user_id: string;
  username: string;
  insult: string;
  timestamp: string;
}

export function BotStatusDashboard({
  initialData = null,
  endpoint = "/api/bot-status",
  pollIntervalMs = 5000,
}: BotStatusDashboardProps) {
  const [snapshot, setSnapshot] = useState<BotStatusSnapshot | null>(initialData);
  const [loading, setLoading] = useState<boolean>(!initialData);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [autoRefresh, setAutoRefresh] = useState<boolean>(true);
  const [configFilter, setConfigFilter] = useState<ConfigFilter>("all");
  const [insults, setInsults] = useState<InsultLogEntry[]>([]);
  const hasSnapshotRef = useRef<boolean>(Boolean(initialData));

  useEffect(() => {
    hasSnapshotRef.current = Boolean(snapshot);
  }, [snapshot]);

  const loadInsults = useCallback(async () => {
    try {
      const res = await fetch("/api/insults-log", { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data.insults)) {
          setInsults(data.insults);
        }
      }
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void loadInsults();
    const timer = setInterval(() => { void loadInsults(); }, 10000);
    return () => clearInterval(timer);
  }, [loadInsults]);

  const loadStatus = useCallback(
    async ({ silent = false }: { silent?: boolean } = {}) => {
      if (!silent && !hasSnapshotRef.current) {
        setLoading(true);
      } else {
        setRefreshing(true);
      }
      try {
        const response = await fetch(endpoint, { cache: "no-store" });
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        const payload = (await response.json()) as BotStatusSnapshot;
        hasSnapshotRef.current = true;
        setSnapshot(payload);
        setError("");
      } catch (err) {
        const msg = err instanceof Error ? err.message : "request failed";
        setError(`Could not load ${endpoint} (${msg}).`);
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [endpoint],
  );

  useEffect(() => {
    void loadStatus({ silent: Boolean(initialData) });
  }, [initialData, loadStatus]);

  useEffect(() => {
    if (!autoRefresh || pollIntervalMs <= 0) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      void loadStatus({ silent: true });
    }, pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [autoRefresh, loadStatus, pollIntervalMs]);

  useEffect(() => {
    const onExternalRefresh = () => {
      void loadStatus({ silent: true });
    };
    window.addEventListener("veida:refresh-status", onExternalRefresh);
    return () => window.removeEventListener("veida:refresh-status", onExternalRefresh);
  }, [loadStatus]);

  const configRows = useMemo(() => {
    if (!snapshot) return [];
    const { rateLimits, envConfig, dailyQuota, credentials } = snapshot;
    const rows = [
      {
        group: "models" as const,
        key: "GEMINI_MODEL",
        scope: "Text & Voice Comprehension",
        value: envConfig.textModel,
        detail: `Fallback: ${envConfig.textFallbackModel}`,
      },
      {
        group: "models" as const,
        key: "GEMINI_TTS_MODEL",
        scope: "Voice Speech Synthesis",
        value: envConfig.ttsModel,
        detail: `Voice: ${envConfig.ttsVoice} · Fallback: ${envConfig.ttsFallbackModel}`,
      },
      {
        group: "models" as const,
        key: "DAILY_TEXT_LIMIT",
        scope: "Daily Text Quota",
        value: `${dailyQuota.text.remaining} / ${dailyQuota.text.limit} remaining`,
        detail: `Used: ${dailyQuota.text.used} (${dailyQuota.timezone})`,
      },
      {
        group: "models" as const,
        key: "DAILY_TTS_LIMIT",
        scope: "Daily TTS Quota",
        value: `${dailyQuota.tts.remaining} / ${dailyQuota.tts.limit} remaining`,
        detail: `Used: ${dailyQuota.tts.used} (${dailyQuota.timezone})`,
      },
      {
        group: "limits" as const,
        key: "GEMINI_TEXT_RPM_LIMIT",
        scope: "Text Rate Limit",
        value: `${rateLimits.textRpmLimit} RPM`,
        detail: `Min wait interval: ${rateLimits.textIntervalSeconds}s`,
      },
      {
        group: "limits" as const,
        key: "GEMINI_TTS_RPM_LIMIT",
        scope: "TTS Rate Limit",
        value: `${rateLimits.ttsRpmLimit} RPM`,
        detail: `Min wait interval: ${rateLimits.ttsIntervalSeconds}s`,
      },
      {
        group: "limits" as const,
        key: "GEMINI_TEXT_INTERVAL_SECONDS",
        scope: "Free-Tier Text Pacing",
        value: `${rateLimits.textIntervalSeconds}s`,
        detail: "Automatic async wait before hitting RPM cap",
      },
      {
        group: "limits" as const,
        key: "GEMINI_TTS_INTERVAL_SECONDS",
        scope: "Free-Tier TTS Pacing",
        value: `${rateLimits.ttsIntervalSeconds}s`,
        detail: "Automatic async wait between synthesized replies",
      },
      {
        group: "limits" as const,
        key: "TTS_CACHE_ENABLED",
        scope: "Pre-Recorded Audio Cache",
        value: envConfig.ttsCacheEnabled ? "Enabled" : "Disabled",
        detail: "Reuses WAV clips in memory & disk with 0 TTS quota",
      },
      {
        group: "limits" as const,
        key: "VOICE_PRIORITY_PAUSE_REACTIONS",
        scope: "Voice Call Priority",
        value: envConfig.voicePriorityPauseReactions ? "Enabled" : "Disabled",
        detail: `Reaction provider: ${envConfig.reactionProvider} (${rateLimits.reactionRpmLimit} RPM · ${rateLimits.reactionCooldownSeconds}s cooldown)`,
      },
      {
        group: "credentials" as const,
        key: "DISCORD_BOT_TOKEN",
        scope: "Discord Gateway Auth",
        value: credentials.discordBotToken ? "Configured" : "Not configured",
        detail: "Required to connect Discord voice & text events",
      },
      {
        group: "credentials" as const,
        key: "GEMINI_API_KEY",
        scope: "Primary Text & TTS Key",
        value: credentials.geminiApiKey ? "Configured" : "Not configured",
        detail: "Used by Gemini 3.1 Flash Lite & Flash Lite TTS",
      },
      {
        group: "credentials" as const,
        key: "GEMINI_REACTIONS_API_KEY",
        scope: "Dedicated Reactions Key",
        value: credentials.geminiReactionsApiKey ? "Configured" : "Sharing GEMINI_API_KEY",
        detail: "Separates emoji reaction budget when set",
      },
    ];

    if (configFilter === "all") return rows;
    return rows.filter((row) => row.group === configFilter);
  }, [configFilter, snapshot]);

  if (loading && !snapshot) {
    return (
      <section className="panel" aria-label="Loading bot status">
        <div className="skeleton-row" />
        <div className="skeleton-row" />
        <div className="skeleton-row" />
      </section>
    );
  }

  if (!snapshot) {
    return (
      <section className="status-banner" data-state="alert">
        <div>
          <h2 className="status-title">Bot Status Unavailable</h2>
          <p className="status-desc">{error || "Unable to fetch bot status."}</p>
        </div>
        <button type="button" className="btn btn-primary" onClick={() => void loadStatus()}>
          Retry Connection
        </button>
      </section>
    );
  }

  const { connection, dailyQuota, rateLimits, envConfig } = snapshot;
  const textQuotaState = getQuotaState(dailyQuota.text);
  const ttsQuotaState = getQuotaState(dailyQuota.tts);

  const bannerState =
    connection.status === "voice_active" || connection.status === "process_online"
      ? "nominal"
      : "warning";

  const bannerSummary = connection.voiceConnected
    ? `Guild ${connection.guildId ?? "—"} · Channel ${connection.channelId ?? "—"} · Connected Users: ${connection.connectedUsers} · DAVE ${connection.daveReady ? "Ready" : "Pending"}`
    : connection.processRunning
      ? `Bot process running (PID ${connection.pid ?? "—"}) · Voice gateway idle`
      : "No active Discord bot process or local voice runtime snapshot detected.";

  return (
    <div className="bot-status-dashboard">
      {error ? (
        <section className="status-banner" data-state="alert">
          <div>
            <h2 className="status-title">Live Refresh Error</h2>
            <p className="status-desc">{error}</p>
          </div>
          <button type="button" className="btn" onClick={() => void loadStatus()}>
            Retry
          </button>
        </section>
      ) : null}

      <section className="status-banner" data-state={bannerState}>
        <div>
          <h2 className="status-title">{connection.label}</h2>
          <p className="status-desc">{bannerSummary}</p>
        </div>
        <div className="actions-row">
          <button
            type="button"
            className="btn"
            aria-pressed={autoRefresh}
            onClick={() => setAutoRefresh((prev) => !prev)}
          >
            {autoRefresh ? `Auto-Refresh (${Math.round(pollIntervalMs / 1000)}s)` : "Auto-Refresh Paused"}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={refreshing}
            onClick={() => void loadStatus()}
          >
            {refreshing ? "Refreshing..." : "Refresh Status"}
          </button>
        </div>
      </section>

      <section className="kpi-grid" aria-label="Bot connection and quota summary">
        <div className="kpi-cell">
          <div className="kpi-label">Real-Time Connection</div>
          <div
            className={`kpi-value ${
              connection.voiceConnected && connection.daveReady
                ? "state-text-nominal"
                : connection.processRunning
                  ? "state-text-nominal"
                  : "state-text-warning"
            }`}
          >
            {connection.voiceConnected
              ? connection.daveReady
                ? "Voice + DAVE Ready"
                : "Voice Handshaking"
              : connection.processRunning
                ? "Bot Online"
                : "Standby"}
          </div>
          <div className="kpi-sub">
            Gateway: <span className="mono-nums">{connection.connState}</span> · Users:{" "}
            <span className="mono-nums">{connection.connectedUsers}</span>
          </div>
        </div>

        <div className="kpi-cell">
          <div className="kpi-label">Text Quota Remaining</div>
          <div className={`kpi-value ${textQuotaState.textClass}`}>
            {dailyQuota.text.remaining} / {dailyQuota.text.limit}
          </div>
          <div className="kpi-sub">
            <span className="mono-nums">{dailyQuota.text.model}</span> · {textQuotaState.label}
          </div>
        </div>

        <div className="kpi-cell">
          <div className="kpi-label">TTS Quota Remaining</div>
          <div className={`kpi-value ${ttsQuotaState.textClass}`}>
            {dailyQuota.tts.remaining} / {dailyQuota.tts.limit}
          </div>
          <div className="kpi-sub">
            <span className="mono-nums">{dailyQuota.tts.model}</span> · {ttsQuotaState.label}
          </div>
        </div>

        <div className="kpi-cell">
          <div className="kpi-label">Free-Tier Rate Limits</div>
          <div className="kpi-value">
            {rateLimits.textRpmLimit} / {rateLimits.ttsRpmLimit} RPM
          </div>
          <div className="kpi-sub">
            Wait Interval: <span className="mono-nums">{rateLimits.textIntervalSeconds}s</span> Text ·{" "}
            <span className="mono-nums">{rateLimits.ttsIntervalSeconds}s</span> TTS
          </div>
        </div>
      </section>

      <section className="panel" aria-label="Daily Model Quotas">
        <div className="section-header">
          <h3 className="section-title">Remaining Daily Model Quota</h3>
          <span className="section-meta mono-nums">
            Reset window: {dailyQuota.dateLA} · {dailyQuota.timezone}
          </span>
        </div>

        <div className="quota-list">
          <div className="quota-row">
            <div className="quota-row-head">
              <div>
                <div className="quota-model-title">
                  Text &amp; Audio Comprehension · <span className="mono-nums">{dailyQuota.text.model}</span>
                </div>
                <div className="meta-inline">
                  Fallback: <span className="mono-nums">{dailyQuota.text.fallbackModel}</span> ·{" "}
                  <span className="mono-nums">{rateLimits.textRpmLimit} RPM</span> ·{" "}
                  <span className="mono-nums">{rateLimits.textIntervalSeconds}s</span> min interval
                </div>
              </div>
              <div className="quota-numbers mono-nums">
                <span className={textQuotaState.textClass}>{textQuotaState.label}</span>
                <span aria-hidden="true"> · </span>
                <strong>{dailyQuota.text.remaining} remaining</strong>
                <span aria-hidden="true"> / </span>
                <span>{dailyQuota.text.limit} daily</span>
                <span aria-hidden="true"> · </span>
                <span>{dailyQuota.text.used} used ({dailyQuota.text.utilizationPct}%)</span>
              </div>
            </div>
            <div
              className="quota-track"
              role="progressbar"
              aria-label="Daily text quota used"
              aria-valuemin={0}
              aria-valuemax={dailyQuota.text.limit}
              aria-valuenow={dailyQuota.text.used}
            >
              <div
                className="quota-fill"
                data-state={textQuotaState.bannerState}
                style={{ width: `${dailyQuota.text.utilizationPct}%` }}
              />
            </div>
          </div>

          <div className="quota-row">
            <div className="quota-row-head">
              <div>
                <div className="quota-model-title">
                  TTS Speech Synthesis · <span className="mono-nums">{dailyQuota.tts.model}</span>
                </div>
                <div className="meta-inline">
                  Voice: <span className="mono-nums">{envConfig.ttsVoice}</span> · Fallback:{" "}
                  <span className="mono-nums">{dailyQuota.tts.fallbackModel}</span> ·{" "}
                  <span className="mono-nums">{rateLimits.ttsRpmLimit} RPM</span> ·{" "}
                  <span className="mono-nums">{rateLimits.ttsIntervalSeconds}s</span> min interval
                </div>
              </div>
              <div className="quota-numbers mono-nums">
                <span className={ttsQuotaState.textClass}>{ttsQuotaState.label}</span>
                <span aria-hidden="true"> · </span>
                <strong>{dailyQuota.tts.remaining} remaining</strong>
                <span aria-hidden="true"> / </span>
                <span>{dailyQuota.tts.limit} daily</span>
                <span aria-hidden="true"> · </span>
                <span>{dailyQuota.tts.used} used ({dailyQuota.tts.utilizationPct}%)</span>
              </div>
            </div>
            <div
              className="quota-track"
              role="progressbar"
              aria-label="Daily TTS quota used"
              aria-valuemin={0}
              aria-valuemax={dailyQuota.tts.limit}
              aria-valuenow={dailyQuota.tts.used}
            >
              <div
                className="quota-fill"
                data-state={ttsQuotaState.bannerState}
                style={{ width: `${dailyQuota.tts.utilizationPct}%` }}
              />
            </div>
          </div>
        </div>
      </section>

      <section className="panel" aria-label="Voice Gateway and DAVE Runtime">
        <div className="section-header">
          <h3 className="section-title">Live Connection &amp; Voice Gateway Runtime</h3>
          <span className="section-meta mono-nums">
            Last voice update: {formatShortTime(connection.lastUpdatedAt)}
          </span>
        </div>
        <div className="kv-grid">
          <div className="kv-item">
            <div className="kv-label">Bot Process</div>
            <div className={`kv-value ${connection.processRunning ? "state-text-nominal" : "state-text-warning"}`}>
              {connection.processRunning ? `Running (PID ${connection.pid ?? "—"})` : "Not detected locally"}
            </div>
          </div>
          <div className="kv-item">
            <div className="kv-label">Discord Voice</div>
            <div className={`kv-value ${connection.voiceConnected ? "state-text-nominal" : "state-text-warning"}`}>
              {connection.voiceConnected
                ? `${connection.connState} (${connection.hasWs ? "WS" : "No WS"} · ${connection.hasSecretKey ? "Key OK" : "No Key"})`
                : `Disconnected (${connection.connState})`}
            </div>
          </div>
          <div className="kv-item">
            <div className="kv-label">Voice Listening Sink</div>
            <div className="kv-value">
              {connection.voiceListening ? "Listening (/escuchar active)" : "Idle"}
            </div>
          </div>
          <div className="kv-item">
            <div className="kv-label">DAVE E2EE Decrypt</div>
            <div className={`kv-value ${connection.daveReady ? "state-text-nominal" : "state-text-warning"}`}>
              {connection.daveReady
                ? `Ready (${connection.daveCanEncrypt ? "Encrypt + Decrypt" : "Decrypt Only"})`
                : "Not Ready"}
            </div>
          </div>
          <div className="kv-item">
            <div className="kv-label">DAVE Epoch &amp; Protocol</div>
            <div className="kv-value">
              {connection.daveProtocolVersion !== null
                ? `v${connection.daveProtocolVersion} · Epoch ${connection.daveEpoch ?? "—"}`
                : "—"}
            </div>
          </div>
          <div className="kv-item">
            <div className="kv-label">Connected Voice Users</div>
            <div className="kv-value">{connection.connectedUsers}</div>
          </div>
        </div>
      </section>

      <section className="panel" aria-label="Environment Rate Limits and Configuration">
        <div className="section-header">
          <h3 className="section-title">Environment Rate Limits &amp; Active Configuration</h3>
          <span className="section-meta">{configRows.length} item(s)</span>
        </div>
        <div className="toolbar">
          <div className="segmented" role="group" aria-label="Filter environment settings">
            <button
              type="button"
              className="seg-btn"
              aria-pressed={configFilter === "all"}
              onClick={() => setConfigFilter("all")}
            >
              All Settings
            </button>
            <button
              type="button"
              className="seg-btn"
              aria-pressed={configFilter === "limits"}
              onClick={() => setConfigFilter("limits")}
            >
              Rate Limits &amp; Pacing
            </button>
            <button
              type="button"
              className="seg-btn"
              aria-pressed={configFilter === "models"}
              onClick={() => setConfigFilter("models")}
            >
              Models &amp; Daily Quotas
            </button>
            <button
              type="button"
              className="seg-btn"
              aria-pressed={configFilter === "credentials"}
              onClick={() => setConfigFilter("credentials")}
            >
              Credentials Status
            </button>
          </div>
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Environment Variable</th>
                <th>Role</th>
                <th>Resolved Value</th>
                <th>Behavior Detail</th>
              </tr>
            </thead>
            <tbody>
              {configRows.map((row) => (
                <tr key={row.key}>
                  <td className="mono-nums">
                    <code>{row.key}</code>
                  </td>
                  <td>{row.scope}</td>
                  <td className="mono-nums">{row.value}</td>
                  <td>{row.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-label="Insults and Offenders Log">
        <div className="section-header">
          <h3 className="section-title">Insults &amp; Offenders Log</h3>
          <span className="section-meta mono-nums">{insults.length} recorded insult(s)</span>
        </div>
        <div className="table-wrap">
          {insults.length === 0 ? (
            <p className="status-desc" style={{ padding: "1rem" }}>No insults recorded yet. Users are behaving (for now).</p>
          ) : (
            <table>
              <thead>
                <tr>
                  <th>Timestamp</th>
                  <th>Username</th>
                  <th>User ID</th>
                  <th>Exact Insult</th>
                </tr>
              </thead>
              <tbody>
                {insults.map((entry, idx) => (
                  <tr key={`${entry.user_id}-${idx}`}>
                    <td className="mono-nums">{formatShortTime(entry.timestamp)}</td>
                    <td><strong>{entry.username}</strong></td>
                    <td className="mono-nums"><code>{entry.user_id}</code></td>
                    <td>{entry.insult}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>
    </div>
  );
}

export default BotStatusDashboard;
