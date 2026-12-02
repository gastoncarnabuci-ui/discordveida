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
  initialHistory?: BotHistorySnapshot | null;
  endpoint?: string;
  historyEndpoint?: string;
  pollIntervalMs?: number;
}

export interface MoodStateInfo {
  mood: string;
  energy: number;
  irritation: number;
  trigger_reason: string;
  related_user_id?: string;
  created_at?: string;
  updated_at?: string | null;
}

export interface InterlocutorEntry {
  user_id: string;
  display_name: string;
  text_count: number;
  voice_count: number;
  total_interactions: number;
  insult_count: number;
  reaction_count: number;
  ignored_count: number;
  last_channel: string;
  first_seen_at: string;
  last_seen_at: string;
  affinity_score: number;
  behavior_policy: string;
  policy_until: string;
  behavior_note: string;
}

export interface ConversationEntry {
  id: number;
  user_id: string;
  display_name: string;
  channel_id: string;
  source: string;
  response_mode: string;
  user_input: string;
  bot_reply: string;
  mood_at_reply: string;
  model_used: string;
  created_at: string;
}

export interface DiaryRuleEntry {
  user_id: string;
  display_name?: string;
  policy: string;
  until: string;
  note: string;
}

export interface DiaryEntryItem {
  time: string;
  entry_type: string;
  response_mode: string;
  mood: string;
  energy: number;
  irritation: number;
  user_id: string;
  display_name: string;
  summary: string;
  behavior_note: string;
}

export interface BotHistorySnapshot {
  fetchedAt: string;
  snapshotPresent: boolean;
  updatedAt: string | null;
  currentMood: MoodStateInfo;
  totals: {
    users: number;
    conversations: number;
    voice_turns: number;
    text_turns: number;
    saved_quota_turns: number;
    ignored_turns: number;
    insults: number;
  };
  topInterlocutors: InterlocutorEntry[];
  recentConversations: ConversationEntry[];
  moodEvents: MoodStateInfo[];
  diary: {
    todayDate: string;
    selectedDate: string;
    availableDates: string[];
    activePolicies: DiaryRuleEntry[];
    selected: {
      exists: boolean;
      date: string;
      mood: string;
      energy: number;
      irritation: number;
      origin: string;
      rules: DiaryRuleEntry[];
      entries: DiaryEntryItem[];
      rawMarkdown: string;
    };
  };
  replit: {
    present: boolean;
    title: string;
    sections: Array<{ heading: string; items: string[] }>;
    pendingItems: string[];
  };
  git: {
    available: boolean;
    source: string;
    note: string;
    commits: Array<{ sha: string; author: string; date: string; message: string; source: string }>;
  };
}

type ConfigFilter = "all" | "limits" | "models" | "credentials";
type HistoryTab = "all" | "diary" | "conversations" | "voice" | "mood" | "replit";

function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const idx = iso.indexOf("T");
  return idx >= 0 ? iso.slice(idx + 1, idx + 13) : iso;
}

function getMoodToneClass(mood: string): string {
  if (mood === "irritated" || mood === "tired_quota") return "state-text-alert";
  if (mood === "engaged" || mood === "playful") return "state-text-nominal";
  return "state-text-warning";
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
  initialHistory = null,
  endpoint = "/api/bot-status",
  historyEndpoint = "/api/bot-history",
  pollIntervalMs = 5000,
}: BotStatusDashboardProps) {
  const [snapshot, setSnapshot] = useState<BotStatusSnapshot | null>(initialData);
  const [loading, setLoading] = useState<boolean>(!initialData);
  const [refreshing, setRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [autoRefresh, setAutoRefresh] = useState<boolean>(true);
  const [configFilter, setConfigFilter] = useState<ConfigFilter>("all");
  const [insults, setInsults] = useState<InsultLogEntry[]>([]);
  const [history, setHistory] = useState<BotHistorySnapshot | null>(initialHistory);
  const [historyLoading, setHistoryLoading] = useState<boolean>(!initialHistory);
  const [historyError, setHistoryError] = useState<string>("");
  const [selectedDiaryDate, setSelectedDiaryDate] = useState<string>(
    initialHistory?.diary?.selectedDate || "",
  );
  const [selectedUserId, setSelectedUserId] = useState<string>("");
  const [historyTab, setHistoryTab] = useState<HistoryTab>("all");
  const [historySearch, setHistorySearch] = useState<string>("");
  const [showRawDiary, setShowRawDiary] = useState<boolean>(false);
  const hasSnapshotRef = useRef<boolean>(Boolean(initialData));
  const hasHistoryRef = useRef<boolean>(Boolean(initialHistory));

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
    hasHistoryRef.current = Boolean(history);
  }, [history]);

  const loadHistory = useCallback(
    async ({ silent = false, date = selectedDiaryDate }: { silent?: boolean; date?: string } = {}) => {
      if (!silent && !hasHistoryRef.current) {
        setHistoryLoading(true);
      }
      try {
        const query = date ? `?date=${encodeURIComponent(date)}` : "";
        const res = await fetch(`${historyEndpoint}${query}`, { cache: "no-store" });
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        const payload = (await res.json()) as BotHistorySnapshot;
        hasHistoryRef.current = true;
        setHistory(payload);
        setHistoryError("");
      } catch (err) {
        const msg = err instanceof Error ? err.message : "request failed";
        setHistoryError(`Could not load ${historyEndpoint} (${msg}).`);
      } finally {
        setHistoryLoading(false);
      }
    },
    [historyEndpoint, selectedDiaryDate],
  );

  useEffect(() => {
    void loadStatus({ silent: Boolean(initialData) });
  }, [initialData, loadStatus]);

  useEffect(() => {
    void loadHistory({ silent: Boolean(initialHistory), date: selectedDiaryDate });
  }, [initialHistory, loadHistory, selectedDiaryDate]);

  useEffect(() => {
    if (!autoRefresh || pollIntervalMs <= 0) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      void loadStatus({ silent: true });
      void loadHistory({ silent: true, date: selectedDiaryDate });
    }, pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [autoRefresh, loadHistory, loadStatus, pollIntervalMs, selectedDiaryDate]);

  useEffect(() => {
    const onExternalRefresh = () => {
      void loadStatus({ silent: true });
      void loadHistory({ silent: true, date: selectedDiaryDate });
    };
    window.addEventListener("veida:refresh-status", onExternalRefresh);
    return () => window.removeEventListener("veida:refresh-status", onExternalRefresh);
  }, [loadHistory, loadStatus, selectedDiaryDate]);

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

  const filteredConversations = useMemo(() => {
    if (!history) return [];
    const q = historySearch.trim().toLowerCase();
    return history.recentConversations.filter((c) => {
      if (selectedUserId && c.user_id !== selectedUserId) return false;
      if (historyTab === "voice" && c.source !== "voice") return false;
      if (q) {
        const hay = `${c.display_name} ${c.user_id} ${c.user_input} ${c.bot_reply} ${c.source} ${c.response_mode} ${c.mood_at_reply}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [history, historySearch, historyTab, selectedUserId]);

  const filteredDiaryEntries = useMemo(() => {
    const entries = history?.diary?.selected?.entries || [];
    const q = historySearch.trim().toLowerCase();
    return entries.filter((e) => {
      if (selectedUserId && e.user_id !== selectedUserId) return false;
      if (q) {
        const hay = `${e.display_name} ${e.user_id} ${e.entry_type} ${e.response_mode} ${e.mood} ${e.summary} ${e.behavior_note}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [history, historySearch, selectedUserId]);

  const filteredMoodEvents = useMemo(() => {
    const events = history?.moodEvents || [];
    const q = historySearch.trim().toLowerCase();
    return events.filter((ev) => {
      if (selectedUserId && ev.related_user_id && ev.related_user_id !== selectedUserId) return false;
      if (q) {
        const hay = `${ev.mood} ${ev.trigger_reason} ${ev.related_user_id || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [history, historySearch, selectedUserId]);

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

      <section className="panel" aria-label="Mood, Daily Diary and Social Pulse">
        <div className="section-header">
          <h3 className="section-title">Mood, Daily Diary &amp; Social Pulse</h3>
          <span className="section-meta mono-nums">
            {history
              ? `Diary ${history.diary.selectedDate} · ${history.totals.conversations} total turns`
              : "Loading memory…"}
          </span>
        </div>

        {historyError ? (
          <div className="status-banner" data-state="warning" style={{ marginBottom: "14px" }}>
            <div>
              <h4 className="status-title">History Sync Warning</h4>
              <p className="status-desc">{historyError}</p>
            </div>
            <button
              type="button"
              className="btn"
              onClick={() => void loadHistory({ date: selectedDiaryDate })}
            >
              Retry History
            </button>
          </div>
        ) : null}

        {historyLoading && !history ? (
          <div>
            <div className="skeleton-row" />
            <div className="skeleton-row" />
          </div>
        ) : history ? (
          <div className="kpi-grid">
            <div className="kpi-cell">
              <div className="kpi-label">Bot Mood State</div>
              <div className={`kpi-value ${getMoodToneClass(history.currentMood.mood)}`}>
                {history.currentMood.mood}
              </div>
              <div className="kpi-sub">
                Energy <span className="mono-nums">{history.currentMood.energy}</span>/100 · Irritation{" "}
                <span className="mono-nums">{history.currentMood.irritation}</span>/100 ·{" "}
                {history.currentMood.trigger_reason}
              </div>
            </div>

            <div className="kpi-cell">
              <div className="kpi-label">Daily Diary ({history.diary.selectedDate})</div>
              <div className="kpi-value">
                {history.diary.selected.entries.length} entries
              </div>
              <div className="kpi-sub">
                {history.diary.selected.exists ? "Active Markdown Log" : "Initializes on Bot Boot"} ·{" "}
                <span className="mono-nums">{history.diary.activePolicies.length}</span> active rule(s)
              </div>
            </div>

            <div className="kpi-cell">
              <div className="kpi-label">Top Interlocutor</div>
              <div className="kpi-value">
                {history.topInterlocutors[0]
                  ? history.topInterlocutors[0].display_name
                  : "—"}
              </div>
              <div className="kpi-sub">
                {history.topInterlocutors[0] ? (
                  <>
                    <span className="mono-nums">{history.topInterlocutors[0].total_interactions}</span> turns ·{" "}
                    <span className="mono-nums">{history.topInterlocutors[0].text_count}</span> text ·{" "}
                    <span className="mono-nums">{history.topInterlocutors[0].voice_count}</span> voice
                  </>
                ) : (
                  "No conversations logged yet"
                )}
              </div>
            </div>

            <div className="kpi-cell">
              <div className="kpi-label">Free-Tier Quota Saved</div>
              <div className="kpi-value state-text-nominal">
                {history.totals.saved_quota_turns}
              </div>
              <div className="kpi-sub">
                Cached/canned turns · Ignored spam:{" "}
                <span className="mono-nums">{history.totals.ignored_turns}</span>
              </div>
            </div>
          </div>
        ) : null}
      </section>

      <section className="panel" aria-label="Top Interlocutors Leaderboard">
        <div className="section-header">
          <h3 className="section-title">Top Interlocutors &amp; Behavior Policies</h3>
          <span className="section-meta mono-nums">
            {history ? `${history.topInterlocutors.length} tracked user(s)` : "0"}
          </span>
        </div>
        <div className="table-wrap">
          {!history || history.topInterlocutors.length === 0 ? (
            <p className="status-desc">
              No interlocutors recorded yet. Mention Veida or use /preguntar or /escuchar to populate rankings.
            </p>
          ) : (
            <table>
              <thead>
                <tr>
                  <th>User</th>
                  <th className="num">Total</th>
                  <th className="num">Text</th>
                  <th className="num">Voice</th>
                  <th className="num">Insults</th>
                  <th className="num">Affinity</th>
                  <th>Diary Policy</th>
                  <th>Last Seen</th>
                </tr>
              </thead>
              <tbody>
                {history.topInterlocutors.map((u) => {
                  const isSelected = selectedUserId === u.user_id;
                  const policyClass =
                    u.behavior_policy === "temp_ignore"
                      ? "state-text-alert"
                      : u.behavior_policy === "extended_cooldown"
                        ? "state-text-warning"
                        : "state-text-nominal";
                  return (
                    <tr
                      key={u.user_id}
                      className={isSelected ? "clickable selected" : "clickable"}
                      onClick={() =>
                        setSelectedUserId((prev) => (prev === u.user_id ? "" : u.user_id))
                      }
                    >
                      <td>
                        <strong>{u.display_name}</strong>{" "}
                        <span className="meta-inline mono-nums">· {u.user_id}</span>
                      </td>
                      <td className="num">{u.total_interactions}</td>
                      <td className="num">{u.text_count}</td>
                      <td className="num">{u.voice_count}</td>
                      <td className="num">{u.insult_count}</td>
                      <td className="num">{u.affinity_score}</td>
                      <td className={policyClass}>
                        {u.behavior_policy}
                        {u.behavior_note ? ` · ${u.behavior_note}` : ""}
                      </td>
                      <td className="mono-nums">{formatShortTime(u.last_seen_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </section>

      <section className="panel" aria-label="Daily Diary, Conversations and Replit History">
        <div className="section-header">
          <h3 className="section-title">Daily Diary, Conversations &amp; Replit / Git History</h3>
          <div className="actions-row">
            <a
              className="btn"
              href={`/api/history-export?format=markdown&date=${encodeURIComponent(selectedDiaryDate || history?.diary.selectedDate || "")}`}
              download
            >
              Export Markdown
            </a>
            <a
              className="btn"
              href={`/api/history-export?format=json&date=${encodeURIComponent(selectedDiaryDate || history?.diary.selectedDate || "")}`}
              download
            >
              Export JSON
            </a>
          </div>
        </div>

        <div className="toolbar">
          <div className="segmented" role="group" aria-label="Filter history timeline">
            {(
              [
                ["all", "All"],
                ["diary", "Daily Diary"],
                ["conversations", "Conversations"],
                ["voice", "Voice"],
                ["mood", "Mood Shifts"],
                ["replit", "Replit & Git"],
              ] as const
            ).map(([tabKey, label]) => (
              <button
                key={tabKey}
                type="button"
                className="seg-btn"
                aria-pressed={historyTab === tabKey}
                onClick={() => setHistoryTab(tabKey)}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="actions-row">
            {history?.diary?.availableDates?.length ? (
              <select
                className="select-input mono-nums"
                aria-label="Select diary date"
                value={selectedDiaryDate || history.diary.selectedDate}
                onChange={(e) => setSelectedDiaryDate(e.target.value)}
              >
                {history.diary.availableDates.map((d) => (
                  <option key={d} value={d}>
                    Diary: {d}
                  </option>
                ))}
              </select>
            ) : null}

            <input
              type="search"
              className="search-input"
              placeholder="Search user, diary, transcript, commit..."
              value={historySearch}
              onChange={(e) => setHistorySearch(e.target.value)}
            />

            {selectedUserId || historySearch ? (
              <button
                type="button"
                className="btn"
                onClick={() => {
                  setSelectedUserId("");
                  setHistorySearch("");
                }}
              >
                Clear Filter
              </button>
            ) : null}
          </div>
        </div>

        {history ? (
          <>
            {historyTab === "all" || historyTab === "diary" ? (
              <div style={{ marginBottom: "18px" }}>
                <div className="section-header">
                  <span className="meta-inline mono-nums">
                    Bitácora Diaria · {history.diary.selectedDate}.md ·{" "}
                    {filteredDiaryEntries.length} entry(s)
                    {history.diary.selected.origin
                      ? ` · Origin: ${history.diary.selected.origin}`
                      : ""}
                  </span>
                  {history.diary.selected.rawMarkdown ? (
                    <button
                      type="button"
                      className="btn"
                      onClick={() => setShowRawDiary((prev) => !prev)}
                    >
                      {showRawDiary ? "Hide Raw .md" : "View Raw .md"}
                    </button>
                  ) : null}
                </div>

                {showRawDiary && history.diary.selected.rawMarkdown ? (
                  <pre className="detail-pre" style={{ marginBottom: "12px" }}>
                    {history.diary.selected.rawMarkdown}
                  </pre>
                ) : null}

                {filteredDiaryEntries.length === 0 ? (
                  <p className="status-desc">
                    No diary entries recorded for {history.diary.selectedDate} yet.
                  </p>
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Time</th>
                          <th>Type · Mode</th>
                          <th>Mood</th>
                          <th>User</th>
                          <th>Diary Summary &amp; Rule Note</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredDiaryEntries.slice().reverse().slice(0, 25).map((entry, idx) => (
                          <tr key={`${entry.time}-${idx}`}>
                            <td className="mono-nums">{entry.time}</td>
                            <td className="mono-nums">
                              {entry.entry_type} · {entry.response_mode}
                            </td>
                            <td className={getMoodToneClass(entry.mood)}>
                              {entry.mood}{" "}
                              <span className="meta-inline mono-nums">
                                · E:{entry.energy}/I:{entry.irritation}
                              </span>
                            </td>
                            <td>{entry.display_name || entry.user_id || "Sistema"}</td>
                            <td>
                              {entry.summary}
                              {entry.behavior_note ? (
                                <span className="meta-inline"> · Note: {entry.behavior_note}</span>
                              ) : null}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            ) : null}

            {historyTab === "all" || historyTab === "conversations" || historyTab === "voice" ? (
              <div style={{ marginBottom: "18px" }}>
                <div className="section-header">
                  <span className="meta-inline mono-nums">
                    Conversations · {filteredConversations.length} record(s)
                  </span>
                </div>
                {filteredConversations.length === 0 ? (
                  <p className="status-desc">
                    No conversations match the current filter.
                  </p>
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Time</th>
                          <th>Source · Mode</th>
                          <th>User</th>
                          <th>Input</th>
                          <th>Reply · Mood</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredConversations.slice(0, 30).map((c) => (
                          <tr key={c.id}>
                            <td className="mono-nums">{formatShortTime(c.created_at)}</td>
                            <td className="mono-nums">
                              {c.source} · {c.response_mode}
                            </td>
                            <td>
                              <strong>{c.display_name || c.user_id}</strong>
                            </td>
                            <td>{c.user_input}</td>
                            <td>
                              {c.bot_reply}{" "}
                              <span className="meta-inline mono-nums">
                                · {c.mood_at_reply}
                                {c.model_used ? ` · ${c.model_used}` : ""}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            ) : null}

            {historyTab === "mood" ? (
              <div style={{ marginBottom: "18px" }}>
                {filteredMoodEvents.length === 0 ? (
                  <p className="status-desc">No mood transitions recorded yet.</p>
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Time</th>
                          <th>Mood</th>
                          <th className="num">Energy</th>
                          <th className="num">Irritation</th>
                          <th>Trigger Reason</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredMoodEvents.map((ev, idx) => (
                          <tr key={`${ev.created_at || idx}-${idx}`}>
                            <td className="mono-nums">{formatShortTime(ev.created_at)}</td>
                            <td className={getMoodToneClass(ev.mood)}>{ev.mood}</td>
                            <td className="num">{ev.energy}</td>
                            <td className="num">{ev.irritation}</td>
                            <td>{ev.trigger_reason}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            ) : null}

            {historyTab === "all" || historyTab === "replit" ? (
              <div>
                <div className="section-header">
                  <span className="meta-inline mono-nums">
                    Replit &amp; Git Context · {history.replit.present ? "replit.md loaded" : "No replit.md"} ·{" "}
                    {history.git.commits.length} commit(s)
                    {history.git.note ? ` · ${history.git.note}` : ""}
                  </span>
                </div>
                {history.replit.pendingItems.length > 0 ? (
                  <div className="detail-box" style={{ marginTop: 0, marginBottom: "12px", borderTop: 0, paddingTop: 0 }}>
                    <div className="section-meta">Pending Notes in replit.md</div>
                    <ul style={{ margin: "6px 0 0", paddingLeft: "18px" }}>
                      {history.replit.pendingItems.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                {history.git.commits.length === 0 ? (
                  <p className="status-desc">
                    No local <code>.git</code> commits detected. Link GitHub or set <code>GITHUB_REPO=owner/repo</code> in environment to sync commits via free-tier ETag cache.
                  </p>
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>Commit</th>
                          <th>Date</th>
                          <th>Author</th>
                          <th>Message</th>
                        </tr>
                      </thead>
                      <tbody>
                        {history.git.commits.map((c, idx) => (
                          <tr key={`${c.sha}-${idx}`}>
                            <td className="mono-nums"><code>{c.sha}</code></td>
                            <td className="mono-nums">{formatShortTime(c.date)}</td>
                            <td>{c.author}</td>
                            <td>{c.message}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            ) : null}
          </>
        ) : null}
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
