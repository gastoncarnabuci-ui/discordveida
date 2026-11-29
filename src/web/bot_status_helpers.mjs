import crypto from "node:crypto";
import fs from "node:fs/promises";
import net from "node:net";
import path from "node:path";

const DEFAULT_DAILY_TEXT_LIMIT = 20;
const DEFAULT_DAILY_TTS_LIMIT = 10;
const DEFAULT_RPM_LIMIT = 5;
const DEFAULT_INTERVAL_SECONDS = 35;
const DEFAULT_REACTION_RPM_LIMIT = 10;
const DEFAULT_REACTION_COOLDOWN_SECONDS = 8;
const DEFAULT_TELEMETRY_STALE_SECONDS = 30;
const DEFAULT_REMOTE_PULL_TIMEOUT_MS = 2500;

export function getPacificDateString(date = new Date()) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/Los_Angeles",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function parseNonNegativeInt(raw, fallback) {
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return fallback;
  }
  const parsed = Number.parseInt(String(raw).trim(), 10);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return fallback;
  }
  return parsed;
}

function parseNonNegativeFloat(candidates, fallback) {
  for (const raw of candidates) {
    if (raw === undefined || raw === null || String(raw).trim() === "") {
      continue;
    }
    const parsed = Number.parseFloat(String(raw).trim());
    if (!Number.isFinite(parsed) || parsed < 0) {
      return fallback;
    }
    return parsed;
  }
  return fallback;
}

function parseBooleanFlag(raw, fallback = true) {
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return fallback;
  }
  return !["0", "false", "no", "off"].includes(String(raw).trim().toLowerCase());
}

function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) {
    return false;
  }
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return Boolean(error && error.code === "EPERM");
  }
}

async function readJsonIfExists(filePath) {
  try {
    const raw = await fs.readFile(filePath, "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (error) {
    if (error && (error.code === "ENOENT" || error instanceof SyntaxError)) {
      return null;
    }
    throw error;
  }
}

export function resolveSafeFilePath(baseDir, configuredPath, fallbackRelative) {
  const root = path.resolve(baseDir || process.cwd());
  const raw = (configuredPath || fallbackRelative || "").trim();
  const resolved = path.resolve(root, raw);
  return resolved;
}

function isPrivateOrBlockedHostname(hostname) {
  const host = String(hostname || "")
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "");
  if (!host) return true;
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local")) {
    return true;
  }
  const ipVersion = net.isIP(host);
  if (ipVersion === 4) {
    const parts = host.split(".").map((n) => Number.parseInt(n, 10));
    const [a, b] = parts;
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    return false;
  }
  if (ipVersion === 6) {
    if (host === "::" || host === "::1") return true;
    if (host.startsWith("fe80:") || host.startsWith("fc") || host.startsWith("fd")) {
      return true;
    }
    if (host.startsWith("::ffff:")) {
      return isPrivateOrBlockedHostname(host.slice(7));
    }
    return false;
  }
  return false;
}

export function validateRemoteTelemetryUrl(rawUrl) {
  if (!rawUrl || !String(rawUrl).trim()) {
    return null;
  }
  try {
    const parsed = new URL(String(rawUrl).trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    if (parsed.username || parsed.password) {
      return null;
    }
    if (isPrivateOrBlockedHostname(parsed.hostname)) {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}

export function verifyTelemetryAuthHeader(authHeader, env = process.env) {
  const configuredToken = (env.VOICE_TELEMETRY_TOKEN || "").trim();
  if (!configuredToken) {
    return { ok: false, status: 503, error: "VOICE_TELEMETRY_TOKEN is not configured on the server." };
  }
  const header = typeof authHeader === "string" ? authHeader.trim() : "";
  if (!header.startsWith("Bearer ")) {
    return { ok: false, status: 401, error: "Missing Bearer authorization header." };
  }
  const suppliedToken = header.slice(7).trim();
  const expectedBuf = Buffer.from(configuredToken, "utf8");
  const suppliedBuf = Buffer.from(suppliedToken, "utf8");
  if (expectedBuf.length !== suppliedBuf.length || !crypto.timingSafeEqual(expectedBuf, suppliedBuf)) {
    return { ok: false, status: 401, error: "Invalid telemetry bearer token." };
  }
  return { ok: true, status: 200, error: null };
}

function asNullableString(val, maxLen = 128) {
  if (val === undefined || val === null) return null;
  const text = String(val).trim();
  return text ? text.slice(0, maxLen) : null;
}

function asNullableFiniteNumber(val) {
  if (typeof val !== "number" || !Number.isFinite(val) || val < 0) {
    return null;
  }
  return Math.round(val * 10) / 10;
}

function asNonNegativeInt(val, fallback = 0) {
  if (typeof val !== "number" || !Number.isFinite(val) || val < 0) {
    return fallback;
  }
  return Math.floor(val);
}

function sanitizePendingTransitions(raw) {
  if (!Array.isArray(raw)) return [];
  return raw.slice(0, 32).map((entry) => {
    if (Array.isArray(entry) && entry.length >= 2) {
      return [asNonNegativeInt(Number(entry[0]), 0), asNonNegativeInt(Number(entry[1]), 0)];
    }
    return [];
  });
}

function sanitizeDiagnosticsSection(rawDiag, decryptionFallback) {
  const src = rawDiag && typeof rawDiag === "object" ? rawDiag : {};
  const ds =
    src.decryption_status && typeof src.decryption_status === "object"
      ? src.decryption_status
      : decryptionFallback || null;
  const streams = Array.isArray(src.streams) ? src.streams.slice(0, 64) : [];
  const windows = Array.isArray(src.windows) ? src.windows.slice(-50) : [];
  const events = Array.isArray(src.events) ? src.events.slice(-200) : [];
  const available = Boolean(ds || streams.length > 0 || windows.length > 0 || events.length > 0);
  return {
    available,
    updated_at: asNullableString(src.updated_at, 64),
    decryption_status: ds,
    streams,
    windows,
    events,
  };
}

export function sanitizeTelemetryPayload(raw, { source = "remote_push", receivedAt = new Date().toISOString() } = {}) {
  const input = raw && typeof raw === "object" ? raw : {};
  const remoteRaw = input.remote_server && typeof input.remote_server === "object" ? input.remote_server : {};
  const gwRaw = input.voice_gateway && typeof input.voice_gateway === "object" ? input.voice_gateway : {};
  const daveRaw = input.dave && typeof input.dave === "object" ? input.dave : {};
  const diagRaw = input.diagnostics && typeof input.diagnostics === "object" ? input.diagnostics : {};
  const storedDs =
    diagRaw.decryption_status && typeof diagRaw.decryption_status === "object"
      ? diagRaw.decryption_status
      : null;

  const connected = Boolean(gwRaw.connected ?? storedDs?.connected ?? false);
  const listening = Boolean(gwRaw.listening ?? storedDs?.listening ?? false);
  const connState = asNullableString(gwRaw.conn_state ?? storedDs?.conn_state, 64) || "disconnected";
  const hasWs = Boolean(gwRaw.has_ws ?? storedDs?.has_ws ?? false);
  const hasSecretKey = Boolean(gwRaw.has_secret_key ?? storedDs?.has_secret_key ?? false);
  const guildId = asNullableString(gwRaw.guild_id ?? storedDs?.guild_id, 64);
  const channelId = asNullableString(gwRaw.channel_id ?? storedDs?.channel_id, 64);
  const voiceLatencyMs = asNullableFiniteNumber(gwRaw.voice_latency_ms ?? storedDs?.voice_latency_ms);
  const gatewayLatencyMs = asNullableFiniteNumber(gwRaw.gateway_latency_ms);

  const protocolVersion = asNonNegativeInt(
    Number(daveRaw.protocol_version ?? storedDs?.dave_protocol_version ?? 0),
    0,
  );
  const downgraded = Boolean(daveRaw.downgraded ?? storedDs?.dave_downgraded ?? false);
  const sessionIsNone = Boolean(daveRaw.session_is_none ?? storedDs?.session_is_none ?? true);
  const sessionReady = Boolean(daveRaw.session_ready ?? storedDs?.session_ready ?? false);
  const sessionCanEncrypt = Boolean(daveRaw.session_can_encrypt ?? storedDs?.session_can_encrypt ?? false);
  const sessionStatus = asNullableString(daveRaw.session_status ?? storedDs?.session_status, 64);
  const sessionEpoch = asNullableString(daveRaw.session_epoch ?? storedDs?.session_epoch, 64);
  const pendingTransitions = sanitizePendingTransitions(
    daveRaw.pending_transitions ?? storedDs?.pending_transitions,
  );

  const connectedUserCount = asNonNegativeInt(
    Number(input.connected_user_count ?? storedDs?.connected_user_count ?? 0),
    0,
  );
  const channelMemberCount = asNonNegativeInt(
    Number(input.channel_member_count ?? storedDs?.channel_member_count ?? 0),
    0,
  );

  const updatedAt = asNullableString(input.updated_at, 64) || receivedAt;

  const synthesizedDecryptionStatus = storedDs || {
    timestamp: updatedAt,
    event: "telemetry_sync",
    guild_id: guildId,
    channel_id: channelId,
    connected,
    listening,
    conn_state: connState,
    dave_protocol_version: protocolVersion,
    dave_downgraded: downgraded,
    pending_transitions: pendingTransitions,
    connected_user_count: connectedUserCount,
    channel_member_count: channelMemberCount,
    voice_latency_ms: voiceLatencyMs,
    session_is_none: sessionIsNone,
    session_ready: sessionReady,
    session_can_encrypt: sessionCanEncrypt,
    session_status: sessionStatus,
    session_epoch: sessionEpoch,
    has_secret_key: hasSecretKey,
    has_ws: hasWs,
  };

  let dailyQuota = null;
  if (input.daily_quota && typeof input.daily_quota === "object") {
    const q = input.daily_quota;
    dailyQuota = {
      date: asNullableString(q.date, 32),
      text: asNonNegativeInt(Number(q.text ?? 0), 0),
      tts: asNonNegativeInt(Number(q.tts ?? 0), 0),
      text_limit: q.text_limit != null ? asNonNegativeInt(Number(q.text_limit), 0) : null,
      tts_limit: q.tts_limit != null ? asNonNegativeInt(Number(q.tts_limit), 0) : null,
    };
  }

  return {
    source,
    received_at: receivedAt,
    updated_at: updatedAt,
    remote_server: {
      bot_online: Boolean(remoteRaw.bot_online ?? connected),
      bot_user_id: asNullableString(remoteRaw.bot_user_id, 64),
      host: asNullableString(remoteRaw.host, 64),
      pid: remoteRaw.pid != null ? asNonNegativeInt(Number(remoteRaw.pid), 0) : null,
      uptime_seconds: asNullableFiniteNumber(remoteRaw.uptime_seconds),
      guilds_count: asNonNegativeInt(Number(remoteRaw.guilds_count ?? 0), 0),
    },
    voice_gateway: {
      connected,
      listening,
      conn_state: connState,
      has_ws: hasWs,
      has_secret_key: hasSecretKey,
      guild_id: guildId,
      channel_id: channelId,
      voice_latency_ms: voiceLatencyMs,
      gateway_latency_ms: gatewayLatencyMs,
    },
    dave: {
      protocol_version: protocolVersion,
      downgraded,
      session_is_none: sessionIsNone,
      session_ready: sessionReady,
      session_can_encrypt: sessionCanEncrypt,
      session_status: sessionStatus,
      session_epoch: sessionEpoch,
      pending_transitions: pendingTransitions,
    },
    connected_user_count: connectedUserCount,
    channel_member_count: channelMemberCount,
    daily_quota: dailyQuota,
    diagnostics: sanitizeDiagnosticsSection(diagRaw, synthesizedDecryptionStatus),
  };
}

export async function saveRemoteTelemetrySnapshot(
  rawPayload,
  { rootDir, env = process.env, now = new Date() } = {},
) {
  const baseDir = rootDir || process.cwd();
  const targetPath = resolveSafeFilePath(
    baseDir,
    env.VOICE_TELEMETRY_FILE,
    "data/remote_voice_telemetry.json",
  );
  const sanitized = sanitizeTelemetryPayload(rawPayload, {
    source: "remote_push",
    receivedAt: now.toISOString(),
  });
  await fs.mkdir(path.dirname(targetPath), { recursive: true });
  const tmpPath = `${targetPath}.${process.pid}.tmp`;
  await fs.writeFile(tmpPath, JSON.stringify(sanitized, null, 2), "utf8");
  await fs.rename(tmpPath, targetPath);
  return sanitized;
}

async function fetchRemoteTelemetryPull({ env = process.env, fetchImpl = globalThis.fetch, now = new Date() } = {}) {
  const validatedUrl = validateRemoteTelemetryUrl(env.REMOTE_BOT_TELEMETRY_URL);
  if (!validatedUrl || typeof fetchImpl !== "function") {
    return null;
  }
  const controller = new AbortController();
  const timeoutMs = parseNonNegativeInt(env.REMOTE_BOT_TELEMETRY_TIMEOUT_MS, DEFAULT_REMOTE_PULL_TIMEOUT_MS);
  const timer = setTimeout(() => controller.abort(), Math.max(500, timeoutMs));
  try {
    const headers = { Accept: "application/json" };
    const token = (env.VOICE_TELEMETRY_TOKEN || "").trim();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    const response = await fetchImpl(validatedUrl, {
      method: "GET",
      headers,
      redirect: "error",
      signal: controller.signal,
    });
    if (!response.ok) {
      return null;
    }
    const json = await response.json();
    if (!json || typeof json !== "object") {
      return null;
    }
    return sanitizeTelemetryPayload(json, {
      source: "remote_pull",
      receivedAt: now.toISOString(),
    });
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function parseIsoAgeSeconds(isoTimestamp, now) {
  if (!isoTimestamp) return null;
  const parsedMs = Date.parse(isoTimestamp);
  if (!Number.isFinite(parsedMs)) return null;
  return Math.max(0, Math.round((now.getTime() - parsedMs) / 100) / 10);
}

export async function readVoiceTelemetry({
  rootDir,
  env = process.env,
  now = new Date(),
  fetchImpl = globalThis.fetch,
} = {}) {
  const baseDir = rootDir || process.cwd();
  const staleThresholdSeconds = parseNonNegativeFloat(
    [env.VOICE_TELEMETRY_STALE_SECONDS],
    DEFAULT_TELEMETRY_STALE_SECONDS,
  );

  const remoteFilePath = resolveSafeFilePath(
    baseDir,
    env.VOICE_TELEMETRY_FILE,
    "data/remote_voice_telemetry.json",
  );
  const pushedRaw = await readJsonIfExists(remoteFilePath);
  const pushedSnapshot = pushedRaw
    ? sanitizeTelemetryPayload(pushedRaw, {
        source: "remote_push",
        receivedAt: asNullableString(pushedRaw.received_at, 64) || now.toISOString(),
      })
    : null;

  const pulledSnapshot = await fetchRemoteTelemetryPull({ env, fetchImpl, now });

  const lockPath = resolveSafeFilePath(baseDir, env.BOT_LOCK_PATH, "/tmp/discord_bot.lock");
  const lockRaw = await readJsonIfExists(lockPath);
  const lockPid = lockRaw && Number.isInteger(lockRaw.pid) ? lockRaw.pid : null;
  const localProcessRunning = lockPid !== null ? isPidAlive(lockPid) : false;

  const diagPath = resolveSafeFilePath(baseDir, env.VOICE_DIAG_FILE, "data/voice_diagnostics.json");
  const localDiagRaw = await readJsonIfExists(diagPath);

  let chosen = null;
  if (pulledSnapshot && pushedSnapshot) {
    const pullAge = parseIsoAgeSeconds(pulledSnapshot.updated_at, now) ?? Infinity;
    const pushAge = parseIsoAgeSeconds(pushedSnapshot.received_at || pushedSnapshot.updated_at, now) ?? Infinity;
    chosen = pushAge <= pullAge ? pushedSnapshot : pulledSnapshot;
  } else {
    chosen = pushedSnapshot || pulledSnapshot;
  }

  if (chosen) {
    const heartbeatIso = chosen.received_at || chosen.updated_at;
    const heartbeatAgeSeconds = parseIsoAgeSeconds(heartbeatIso, now);
    const isStale =
      heartbeatAgeSeconds !== null && staleThresholdSeconds > 0
        ? heartbeatAgeSeconds > staleThresholdSeconds
        : false;
    return {
      fetchedAt: now.toISOString(),
      source: chosen.source,
      isStale,
      staleThresholdSeconds,
      heartbeatAgeSeconds,
      lastHeartbeatAt: heartbeatIso,
      remoteServer: chosen.remote_server,
      voiceGateway: {
        connected: Boolean(chosen.voice_gateway.connected),
        listening: Boolean(chosen.voice_gateway.listening),
        connState: chosen.voice_gateway.conn_state,
        hasWs: Boolean(chosen.voice_gateway.has_ws),
        hasSecretKey: Boolean(chosen.voice_gateway.has_secret_key),
        guildId: chosen.voice_gateway.guild_id,
        channelId: chosen.voice_gateway.channel_id,
        voiceLatencyMs: chosen.voice_gateway.voice_latency_ms,
        gatewayLatencyMs: chosen.voice_gateway.gateway_latency_ms,
      },
      dave: {
        protocolVersion: chosen.dave.protocol_version,
        downgraded: Boolean(chosen.dave.downgraded),
        sessionIsNone: Boolean(chosen.dave.session_is_none),
        sessionReady: Boolean(chosen.dave.session_ready),
        sessionCanEncrypt: Boolean(chosen.dave.session_can_encrypt),
        sessionStatus: chosen.dave.session_status,
        sessionEpoch: chosen.dave.session_epoch,
        pendingTransitions: chosen.dave.pending_transitions,
      },
      connectedUserCount: chosen.connected_user_count,
      channelMemberCount: chosen.channel_member_count,
      dailyQuota: chosen.daily_quota,
      diagnostics: chosen.diagnostics,
    };
  }

  if (localDiagRaw || localProcessRunning) {
    const ds =
      localDiagRaw && typeof localDiagRaw.decryption_status === "object"
        ? localDiagRaw.decryption_status
        : null;
    const updatedAt = localDiagRaw && typeof localDiagRaw.updated_at === "string" ? localDiagRaw.updated_at : null;
    const heartbeatAgeSeconds = parseIsoAgeSeconds(updatedAt, now);
    const voiceConnected = Boolean(ds && ds.connected);
    return {
      fetchedAt: now.toISOString(),
      source: "local_snapshot",
      isStale:
        !localProcessRunning &&
        heartbeatAgeSeconds !== null &&
        staleThresholdSeconds > 0 &&
        heartbeatAgeSeconds > staleThresholdSeconds,
      staleThresholdSeconds,
      heartbeatAgeSeconds,
      lastHeartbeatAt: updatedAt,
      remoteServer: {
        bot_online: localProcessRunning || voiceConnected,
        bot_user_id: null,
        host: "local",
        pid: localProcessRunning ? lockPid : null,
        uptime_seconds: null,
        guilds_count: voiceConnected ? 1 : 0,
      },
      voiceGateway: {
        connected: voiceConnected,
        listening: Boolean(ds && ds.listening),
        connState: String((ds && ds.conn_state) || (localProcessRunning ? "connected_idle" : "offline")),
        hasWs: Boolean(ds && ds.has_ws),
        hasSecretKey: Boolean(ds && ds.has_secret_key),
        guildId: ds && ds.guild_id != null ? String(ds.guild_id) : null,
        channelId: ds && ds.channel_id != null ? String(ds.channel_id) : null,
        voiceLatencyMs: ds ? asNullableFiniteNumber(ds.voice_latency_ms) : null,
        gatewayLatencyMs: null,
      },
      dave: {
        protocolVersion: ds && ds.dave_protocol_version != null ? Number(ds.dave_protocol_version) : 0,
        downgraded: Boolean(ds && ds.dave_downgraded),
        sessionIsNone: ds ? Boolean(ds.session_is_none) : true,
        sessionReady: Boolean(ds && ds.session_ready),
        sessionCanEncrypt: Boolean(ds && ds.session_can_encrypt),
        sessionStatus: ds && ds.session_status != null ? String(ds.session_status) : null,
        sessionEpoch: ds && ds.session_epoch != null ? String(ds.session_epoch) : null,
        pendingTransitions: ds && Array.isArray(ds.pending_transitions) ? ds.pending_transitions : [],
      },
      connectedUserCount: ds && Number.isFinite(ds.connected_user_count) ? Number(ds.connected_user_count) : 0,
      channelMemberCount: ds && Number.isFinite(ds.channel_member_count) ? Number(ds.channel_member_count) : 0,
      dailyQuota: null,
      diagnostics: sanitizeDiagnosticsSection(localDiagRaw, ds),
    };
  }

  return {
    fetchedAt: now.toISOString(),
    source: "offline",
    isStale: false,
    staleThresholdSeconds,
    heartbeatAgeSeconds: null,
    lastHeartbeatAt: null,
    remoteServer: {
      bot_online: false,
      bot_user_id: null,
      host: null,
      pid: null,
      uptime_seconds: null,
      guilds_count: 0,
    },
    voiceGateway: {
      connected: false,
      listening: false,
      connState: "offline",
      hasWs: false,
      hasSecretKey: false,
      guildId: null,
      channelId: null,
      voiceLatencyMs: null,
      gatewayLatencyMs: null,
    },
    dave: {
      protocolVersion: 0,
      downgraded: false,
      sessionIsNone: true,
      sessionReady: false,
      sessionCanEncrypt: false,
      sessionStatus: null,
      sessionEpoch: null,
      pendingTransitions: [],
    },
    connectedUserCount: 0,
    channelMemberCount: 0,
    dailyQuota: null,
    diagnostics: sanitizeDiagnosticsSection(null, null),
  };
}

export async function readBotStatus({
  rootDir,
  env = process.env,
  now = new Date(),
  fetchImpl = globalThis.fetch,
} = {}) {
  const baseDir = rootDir || process.cwd();
  const dateLA = getPacificDateString(now);

  const textModel = (env.GEMINI_MODEL || "").trim() || "gemini-3.1-flash-lite";
  const textFallbackModel = (env.GEMINI_FALLBACK_MODEL || "").trim() || "gemini-4-hydrogen";
  const ttsModel = (env.GEMINI_TTS_MODEL || "").trim() || "gemini-3.8-flash-lite-tts";
  const ttsFallbackModel = (env.GEMINI_FALLBACK_TTS_MODEL || "").trim() || "gemini-3.8-flash-tts";
  const ttsVoice = (env.GEMINI_TTS_VOICE || "").trim() || "Charon";
  const reactionProvider = (env.REACTION_API_PROVIDER || "").trim() || "decisions";
  const ttsCacheEnabled = parseBooleanFlag(env.TTS_CACHE_ENABLED, true);
  const voicePriorityPauseReactions = parseBooleanFlag(env.VOICE_PRIORITY_PAUSE_REACTIONS, true);

  const textLimit = parseNonNegativeInt(env.DAILY_TEXT_LIMIT, DEFAULT_DAILY_TEXT_LIMIT);
  const ttsLimit = parseNonNegativeInt(env.DAILY_TTS_LIMIT, DEFAULT_DAILY_TTS_LIMIT);
  const sharedRpmLimit = parseNonNegativeInt(env.GEMINI_RPM_LIMIT, DEFAULT_RPM_LIMIT);
  const textRpmLimit = parseNonNegativeInt(env.GEMINI_TEXT_RPM_LIMIT, sharedRpmLimit);
  const ttsRpmLimit = parseNonNegativeInt(env.GEMINI_TTS_RPM_LIMIT, sharedRpmLimit);
  const textIntervalSeconds = parseNonNegativeFloat(
    [env.GEMINI_TEXT_INTERVAL_SECONDS, env.GEMINI_MIN_INTERVAL_SECONDS, env.VOICE_MIN_INTERVAL_SECONDS],
    DEFAULT_INTERVAL_SECONDS,
  );
  const ttsIntervalSeconds = parseNonNegativeFloat(
    [env.GEMINI_TTS_INTERVAL_SECONDS, env.GEMINI_MIN_INTERVAL_SECONDS, env.VOICE_MIN_INTERVAL_SECONDS],
    DEFAULT_INTERVAL_SECONDS,
  );
  const reactionRpmLimit = parseNonNegativeInt(env.REACTION_RPM_LIMIT, DEFAULT_REACTION_RPM_LIMIT);
  const reactionCooldownSeconds = parseNonNegativeFloat(
    [env.REACTION_COOLDOWN_SECONDS],
    DEFAULT_REACTION_COOLDOWN_SECONDS,
  );

  const telemetry = await readVoiceTelemetry({ rootDir: baseDir, env, now, fetchImpl });

  const quotaPath = resolveSafeFilePath(baseDir, env.GEMINI_QUOTA_FILE, "data/gemini_quota.json");
  const quotaRaw = await readJsonIfExists(quotaPath);
  const localQuotaIsToday = Boolean(quotaRaw && quotaRaw.date === dateLA);
  const remoteQuota = telemetry.dailyQuota;
  const remoteQuotaIsToday = Boolean(remoteQuota && remoteQuota.date === dateLA);

  let textUsed = localQuotaIsToday && Number.isInteger(quotaRaw.text) ? Math.max(0, quotaRaw.text) : 0;
  let ttsUsed = localQuotaIsToday && Number.isInteger(quotaRaw.tts) ? Math.max(0, quotaRaw.tts) : 0;
  let effectiveTextLimit = textLimit;
  let effectiveTtsLimit = ttsLimit;
  let quotaFilePresent = Boolean(quotaRaw);

  if (remoteQuotaIsToday && (!localQuotaIsToday || telemetry.source === "remote_push" || telemetry.source === "remote_pull")) {
    textUsed = Math.max(0, remoteQuota.text);
    ttsUsed = Math.max(0, remoteQuota.tts);
    if (Number.isInteger(remoteQuota.text_limit) && remoteQuota.text_limit > 0) {
      effectiveTextLimit = remoteQuota.text_limit;
    }
    if (Number.isInteger(remoteQuota.tts_limit) && remoteQuota.tts_limit > 0) {
      effectiveTtsLimit = remoteQuota.tts_limit;
    }
    quotaFilePresent = true;
  }

  const textRemaining = Math.max(0, effectiveTextLimit - textUsed);
  const ttsRemaining = Math.max(0, effectiveTtsLimit - ttsUsed);
  const textUtilizationPct =
    effectiveTextLimit > 0 ? Math.min(100, Math.round((textUsed / effectiveTextLimit) * 100)) : 100;
  const ttsUtilizationPct =
    effectiveTtsLimit > 0 ? Math.min(100, Math.round((ttsUsed / effectiveTtsLimit) * 100)) : 100;

  const isRemote = telemetry.source === "remote_push" || telemetry.source === "remote_pull";
  const botOnline = Boolean(telemetry.remoteServer.bot_online);
  const voiceConnected = Boolean(telemetry.voiceGateway.connected);
  const voiceListening = Boolean(telemetry.voiceGateway.listening);

  let connectionStatus = "offline";
  let connectionLabel = "Bot Offline";
  if (telemetry.isStale && isRemote) {
    connectionStatus = "stale";
    connectionLabel = "Remote Telemetry Stale";
  } else if (voiceConnected) {
    connectionStatus = "voice_active";
    connectionLabel = voiceListening ? "Voice Connected & Listening" : "Voice Connected";
  } else if (botOnline) {
    connectionStatus = "process_online";
    connectionLabel = isRemote ? "Remote Bot Online" : "Bot Process Online";
  }

  return {
    fetchedAt: now.toISOString(),
    connection: {
      status: connectionStatus,
      label: connectionLabel,
      processRunning: botOnline,
      pid: telemetry.remoteServer.pid,
      voiceConnected,
      voiceListening,
      connState: telemetry.voiceGateway.connState,
      guildId: telemetry.voiceGateway.guildId,
      channelId: telemetry.voiceGateway.channelId,
      daveReady: telemetry.dave.sessionReady,
      daveCanEncrypt: telemetry.dave.sessionCanEncrypt,
      daveProtocolVersion: telemetry.dave.protocolVersion,
      daveEpoch: telemetry.dave.sessionEpoch,
      connectedUsers: telemetry.connectedUserCount,
      channelMembers: telemetry.channelMemberCount,
      hasSecretKey: telemetry.voiceGateway.hasSecretKey,
      hasWs: telemetry.voiceGateway.hasWs,
      voiceLatencyMs: telemetry.voiceGateway.voiceLatencyMs,
      gatewayLatencyMs: telemetry.voiceGateway.gatewayLatencyMs,
      lastUpdatedAt: telemetry.lastHeartbeatAt,
      telemetrySource: telemetry.source,
      isStale: telemetry.isStale,
      heartbeatAgeSeconds: telemetry.heartbeatAgeSeconds,
      remoteHost: telemetry.remoteServer.host,
      uptimeSeconds: telemetry.remoteServer.uptime_seconds,
      guildsCount: telemetry.remoteServer.guilds_count,
    },
    telemetry: {
      source: telemetry.source,
      isStale: telemetry.isStale,
      heartbeatAgeSeconds: telemetry.heartbeatAgeSeconds,
      lastHeartbeatAt: telemetry.lastHeartbeatAt,
      remoteServer: telemetry.remoteServer,
      voiceGateway: telemetry.voiceGateway,
      dave: telemetry.dave,
      connectedUserCount: telemetry.connectedUserCount,
      channelMemberCount: telemetry.channelMemberCount,
    },
    dailyQuota: {
      dateLA,
      timezone: "America/Los_Angeles",
      quotaFilePresent,
      text: {
        model: textModel,
        fallbackModel: textFallbackModel,
        used: textUsed,
        limit: effectiveTextLimit,
        remaining: textRemaining,
        utilizationPct: textUtilizationPct,
      },
      tts: {
        model: ttsModel,
        fallbackModel: ttsFallbackModel,
        voice: ttsVoice,
        used: ttsUsed,
        limit: effectiveTtsLimit,
        remaining: ttsRemaining,
        utilizationPct: ttsUtilizationPct,
      },
    },
    rateLimits: {
      textRpmLimit,
      ttsRpmLimit,
      textIntervalSeconds,
      ttsIntervalSeconds,
      reactionRpmLimit,
      reactionCooldownSeconds,
    },
    envConfig: {
      textModel,
      textFallbackModel,
      ttsModel,
      ttsFallbackModel,
      ttsVoice,
      reactionProvider,
      ttsCacheEnabled,
      voicePriorityPauseReactions,
      remoteTelemetryUrlConfigured: Boolean(validateRemoteTelemetryUrl(env.REMOTE_BOT_TELEMETRY_URL)),
    },
    credentials: {
      discordBotToken: Boolean((env.DISCORD_BOT_TOKEN || "").trim()),
      geminiApiKey: Boolean((env.GEMINI_API_KEY || "").trim()),
      geminiReactionsApiKey: Boolean((env.GEMINI_REACTIONS_API_KEY || "").trim()),
      voiceTelemetryToken: Boolean((env.VOICE_TELEMETRY_TOKEN || "").trim()),
    },
  };
}
