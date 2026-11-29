import fs from "node:fs/promises";
import path from "node:path";

const DEFAULT_DAILY_TEXT_LIMIT = 20;
const DEFAULT_DAILY_TTS_LIMIT = 10;
const DEFAULT_RPM_LIMIT = 5;
const DEFAULT_INTERVAL_SECONDS = 35;
const DEFAULT_REACTION_RPM_LIMIT = 10;
const DEFAULT_REACTION_COOLDOWN_SECONDS = 8;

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

export async function readBotStatus({
  rootDir,
  env = process.env,
  now = new Date(),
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

  const quotaPath = path.resolve(baseDir, env.GEMINI_QUOTA_FILE || "data/gemini_quota.json");
  const quotaRaw = await readJsonIfExists(quotaPath);
  const quotaIsToday = Boolean(quotaRaw && quotaRaw.date === dateLA);
  const textUsed = quotaIsToday && Number.isInteger(quotaRaw.text) ? Math.max(0, quotaRaw.text) : 0;
  const ttsUsed = quotaIsToday && Number.isInteger(quotaRaw.tts) ? Math.max(0, quotaRaw.tts) : 0;

  const textRemaining = Math.max(0, textLimit - textUsed);
  const ttsRemaining = Math.max(0, ttsLimit - ttsUsed);
  const textUtilizationPct = textLimit > 0 ? Math.min(100, Math.round((textUsed / textLimit) * 100)) : 100;
  const ttsUtilizationPct = ttsLimit > 0 ? Math.min(100, Math.round((ttsUsed / ttsLimit) * 100)) : 100;

  const lockPath = path.resolve(baseDir, env.BOT_LOCK_PATH || "/tmp/discord_bot.lock");
  const lockRaw = await readJsonIfExists(lockPath);
  const lockPid = lockRaw && Number.isInteger(lockRaw.pid) ? lockRaw.pid : null;
  const processRunning = lockPid !== null ? isPidAlive(lockPid) : false;

  const diagPath = path.resolve(baseDir, env.VOICE_DIAG_FILE || "data/voice_diagnostics.json");
  const diagRaw = await readJsonIfExists(diagPath);
  const ds = diagRaw && typeof diagRaw.decryption_status === "object" ? diagRaw.decryption_status : null;

  const voiceConnected = Boolean(ds && ds.connected);
  const voiceListening = Boolean(ds && ds.listening);
  const connState = (ds && ds.conn_state) || (processRunning ? "connected_idle" : "offline");

  let connectionStatus = "offline";
  let connectionLabel = "Bot Offline";
  if (voiceConnected) {
    connectionStatus = "voice_active";
    connectionLabel = voiceListening ? "Voice Connected & Listening" : "Voice Connected";
  } else if (processRunning) {
    connectionStatus = "process_online";
    connectionLabel = "Bot Process Online";
  }

  return {
    fetchedAt: now.toISOString(),
    connection: {
      status: connectionStatus,
      label: connectionLabel,
      processRunning,
      pid: processRunning ? lockPid : null,
      voiceConnected,
      voiceListening,
      connState: String(connState),
      guildId: ds && ds.guild_id != null ? ds.guild_id : null,
      channelId: ds && ds.channel_id != null ? ds.channel_id : null,
      daveReady: Boolean(ds && ds.session_ready),
      daveCanEncrypt: Boolean(ds && ds.session_can_encrypt),
      daveProtocolVersion: ds && ds.dave_protocol_version != null ? ds.dave_protocol_version : null,
      daveEpoch: ds && ds.session_epoch != null ? String(ds.session_epoch) : null,
      connectedUsers: ds && Number.isFinite(ds.connected_user_count) ? ds.connected_user_count : 0,
      hasSecretKey: Boolean(ds && ds.has_secret_key),
      hasWs: Boolean(ds && ds.has_ws),
      lastUpdatedAt: diagRaw && typeof diagRaw.updated_at === "string" ? diagRaw.updated_at : null,
    },
    dailyQuota: {
      dateLA,
      timezone: "America/Los_Angeles",
      quotaFilePresent: Boolean(quotaRaw),
      text: {
        model: textModel,
        fallbackModel: textFallbackModel,
        used: textUsed,
        limit: textLimit,
        remaining: textRemaining,
        utilizationPct: textUtilizationPct,
      },
      tts: {
        model: ttsModel,
        fallbackModel: ttsFallbackModel,
        voice: ttsVoice,
        used: ttsUsed,
        limit: ttsLimit,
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
    },
    credentials: {
      discordBotToken: Boolean((env.DISCORD_BOT_TOKEN || "").trim()),
      geminiApiKey: Boolean((env.GEMINI_API_KEY || "").trim()),
      geminiReactionsApiKey: Boolean((env.GEMINI_REACTIONS_API_KEY || "").trim()),
    },
  };
}
