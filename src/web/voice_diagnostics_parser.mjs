function parseBool(value) {
  if (typeof value === "boolean") return value;
  const normalized = String(value ?? "").trim().toLowerCase();
  if (normalized === "true" || normalized === "1") return true;
  if (normalized === "false" || normalized === "0") return false;
  return false;
}

function parseIntOrZero(value) {
  const parsed = Number.parseInt(String(value ?? "0"), 10);
  return Number.isFinite(parsed) ? parsed : 0;
}

function parseFloatOrZero(value) {
  const parsed = Number.parseFloat(String(value ?? "0"));
  return Number.isFinite(parsed) ? parsed : 0;
}

function parseNullableId(value) {
  if (value === undefined || value === null) return null;
  const trimmed = String(value).trim();
  if (!trimmed || trimmed === "None" || trimmed === "null") return null;
  return trimmed;
}

function parseDictLiteral(text) {
  const result = {};
  if (!text) return result;
  const regex = /['"]([A-Za-z0-9_.-]+)['"]\s*:\s*(-?\d+)/g;
  let match;
  while ((match = regex.exec(text)) !== null) {
    result[match[1]] = Number.parseInt(match[2], 10);
  }
  return result;
}

function parseListLiteral(text) {
  if (!text) return [];
  return text
    .split(",")
    .map((item) => item.trim().replace(/^['"]|['"]$/g, ""))
    .filter((item) => item && item !== "[]");
}

function extractLineTimestamp(line) {
  const isoMatch = line.match(/\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?)\b/);
  if (isoMatch) {
    return isoMatch[1].replace(",", ".").replace(" ", "T");
  }
  return new Date().toISOString();
}

function extractKeyValues(segment) {
  const values = {};
  const regex = /([a-zA-Z0-9_]+)=((?:\{[^}]*\})|(?:\[[^\]]*\])|(?:[^\s|]+))/g;
  let match;
  while ((match = regex.exec(segment)) !== null) {
    values[match[1]] = match[2];
  }
  return values;
}

export function parseDiagnosticLogs(rawText) {
  const lines = String(rawText || "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  let matchedLines = 0;
  let latestDaveState = null;
  const streamMap = new Map();
  const windows = [];
  const events = [];

  const getOrCreateStream = (guildId, userId) => {
    const key = `${guildId ?? "none"}:${userId ?? "none"}`;
    let stream = streamMap.get(key);
    if (!stream) {
      stream = {
        guild_id: guildId,
        user_id: userId,
        dave_decrypted_packets: 0,
        dave_passthrough_packets: 0,
        dave_dropped_packets: {},
        sink_packets_total: 0,
        sink_packets_valid_audio: 0,
        sink_packets_silent: 0,
        sink_packets_invalid: 0,
        sink_ignored_while_playing: 0,
        last_peak_abs: 0,
        last_rms: 0,
      };
      streamMap.set(key, stream);
    }
    return stream;
  };

  for (const line of lines) {
    const timestamp = extractLineTimestamp(line);

    if (line.includes("TEMP_VOICE_STATE")) {
      matchedLines += 1;
      const kv = extractKeyValues(line.slice(line.indexOf("TEMP_VOICE_STATE")));
      const state = {
        timestamp,
        event: kv.event || "state_update",
        guild_id: parseNullableId(kv.guild),
        channel_id: parseNullableId(kv.channel),
        connected: parseBool(kv.connected),
        listening: parseBool(kv.listening),
        conn_state: kv.conn_state || "unknown",
        dave_protocol_version: parseIntOrZero(kv.dave_v),
        dave_downgraded: false,
        pending_transitions: kv.pending ? parseListLiteral(kv.pending.slice(1, -1)) : [],
        connected_user_count: parseIntOrZero(kv.users),
        session_is_none: parseBool(kv.session_is_none),
        session_ready: parseBool(kv.ready),
        session_can_encrypt: parseBool(kv.can_encrypt),
        session_status: kv.status && kv.status !== "None" ? kv.status : null,
        session_epoch: kv.epoch && kv.epoch !== "None" ? kv.epoch : null,
        has_secret_key: parseBool(kv.has_key),
        has_ws: kv.conn_state ? kv.conn_state !== "unknown" : false,
      };
      latestDaveState = state;
      events.push({
        timestamp,
        level: line.includes(" WARNING ") ? "WARNING" : "INFO",
        category: "dave_state",
        guild_id: state.guild_id,
        user_id: null,
        stage: state.event,
        verdict: state.session_ready ? "dave_ready" : "dave_unready",
        detail: `conn_state=${state.conn_state} dave_v=${state.dave_protocol_version} session_is_none=${state.session_is_none} ready=${state.session_ready} can_encrypt=${state.session_can_encrypt}`,
        raw: line,
      });
      continue;
    }

    if (line.includes("TEMP_RAW_PACKET_WINDOW")) {
      matchedLines += 1;
      const kv = extractKeyValues(line.slice(line.indexOf("TEMP_RAW_PACKET_WINDOW")));
      const guildId = parseNullableId(kv.guild);
      const users = kv.users ? parseListLiteral(kv.users.slice(1, -1)) : [];
      const win = {
        timestamp,
        guild_id: guildId,
        window_s: parseFloatOrZero(kv.window_s || "30"),
        final: parseBool(kv.final),
        sink_packets: parseIntOrZero(kv.sink_packets),
        sink_pcm_bytes: parseIntOrZero(kv.sink_pcm_bytes),
        raw_decrypted_payload_bytes: parseIntOrZero(kv.raw_decrypted_payload_bytes),
        user_none_packets: parseIntOrZero(kv.user_none_packets),
        users,
        dave_decrypted_delta: parseIntOrZero(kv.dave_decrypted_delta),
        dave_drops_delta: parseIntOrZero(kv.dave_drops_delta),
        dave_drops_total: parseDictLiteral(kv.dave_drops_total),
        verdict: kv.verdict || "unknown",
      };
      windows.push(win);
      events.push({
        timestamp,
        level: win.verdict === "dropped_before_sink_by_dave" ? "WARNING" : "INFO",
        category: "window",
        guild_id: guildId,
        user_id: users.length === 1 ? users[0] : null,
        stage: "raw_packet_window",
        verdict: win.verdict,
        detail: `window_s=${win.window_s} sink_packets=${win.sink_packets} sink_pcm_bytes=${win.sink_pcm_bytes} payload_bytes=${win.raw_decrypted_payload_bytes} dave_drops_delta=${win.dave_drops_delta}`,
        raw: line,
      });
      continue;
    }

    if (line.includes("TEMP_VOICE_DIAG")) {
      matchedLines += 1;
      const kv = extractKeyValues(line.slice(line.indexOf("TEMP_VOICE_DIAG")));
      const guildId = parseNullableId(kv.guild);
      const userId = parseNullableId(kv.user);
      const stream = getOrCreateStream(guildId, userId);
      const daveDrops = parseDictLiteral(kv.dave_drops);
      stream.dave_decrypted_packets = Math.max(stream.dave_decrypted_packets, parseIntOrZero(kv.dave_decrypted));
      stream.dave_passthrough_packets = Math.max(stream.dave_passthrough_packets, parseIntOrZero(kv.dave_passthrough));
      for (const [reason, count] of Object.entries(daveDrops)) {
        stream.dave_dropped_packets[reason] = Math.max(stream.dave_dropped_packets[reason] || 0, count);
      }
      stream.sink_packets_total = Math.max(stream.sink_packets_total, parseIntOrZero(kv.sink_total));
      stream.sink_packets_valid_audio = Math.max(stream.sink_packets_valid_audio, parseIntOrZero(kv.sink_valid_audio));
      stream.sink_packets_silent = Math.max(stream.sink_packets_silent, parseIntOrZero(kv.sink_silent));
      stream.sink_packets_invalid = Math.max(stream.sink_packets_invalid, parseIntOrZero(kv.sink_invalid));
      stream.sink_ignored_while_playing = Math.max(stream.sink_ignored_while_playing, parseIntOrZero(kv.sink_playing_ignored));
      stream.last_peak_abs = parseIntOrZero(kv.last_peak);
      stream.last_rms = parseFloatOrZero(kv.last_rms);

      const stage = kv.stage || kv.trigger || "packet_diag";
      const isDrop = stage.includes("dave_drop") || stage.includes("invalid") || stage.includes("silence") || stage.includes("dropped") || stage.includes("rejected");
      events.push({
        timestamp,
        level: line.includes(" WARNING ") || isDrop ? "WARNING" : "INFO",
        category: stage.includes("dave_drop") ? "dave_drop" : stage.includes("sink_") ? "sink" : "pipeline",
        guild_id: guildId,
        user_id: userId,
        stage,
        verdict: kv.reason ? `drop:${kv.reason}` : kv.valid_audio !== undefined ? `valid_audio=${kv.valid_audio}` : null,
        dave_decrypted: stream.dave_decrypted_packets,
        dave_drops: daveDrops,
        sink_total: stream.sink_packets_total,
        sink_valid_audio: stream.sink_packets_valid_audio,
        sink_silent: stream.sink_packets_silent,
        last_peak: stream.last_peak_abs,
        last_rms: stream.last_rms,
        detail: line.slice(line.indexOf("TEMP_VOICE_DIAG") + "TEMP_VOICE_DIAG".length).trim(),
        raw: line,
      });
      continue;
    }

    if (line.includes("DIAG DAVE:") || line.includes("Dropped DAVE audio packet") || line.includes("Dropped outgoing voice packet")) {
      matchedLines += 1;
      const kv = extractKeyValues(line);
      const userId = parseNullableId(kv.member);
      const stream = getOrCreateStream(null, userId);
      const reason = line.includes("Dropped outgoing")
        ? "outgoing_not_ready"
        : kv.session_is_none === "True"
          ? "session_is_none"
          : kv.ready === "False"
            ? "session_not_ready"
            : "dave_drop";
      stream.dave_dropped_packets[reason] = (stream.dave_dropped_packets[reason] || 0) + 1;
      latestDaveState = {
        timestamp,
        event: "diag_dave_drop",
        guild_id: null,
        channel_id: null,
        connected: true,
        listening: true,
        conn_state: latestDaveState?.conn_state || "connected",
        dave_protocol_version: parseIntOrZero(kv.protocol_version || "1"),
        dave_downgraded: false,
        pending_transitions: [],
        connected_user_count: latestDaveState?.connected_user_count || 0,
        session_is_none: parseBool(kv.session_is_none),
        session_ready: parseBool(kv.ready),
        session_can_encrypt: parseBool(kv.session_can_encrypt || kv.can_encrypt),
        session_status: latestDaveState?.session_status || null,
        session_epoch: kv.epoch || null,
        has_secret_key: latestDaveState?.has_secret_key ?? true,
        has_ws: true,
      };
      events.push({
        timestamp,
        level: "WARNING",
        category: "dave_drop",
        guild_id: null,
        user_id: userId,
        stage: "dave_drop",
        verdict: reason,
        detail: line,
        raw: line,
      });
      continue;
    }

    if (line.includes("Dispatching voice utterance")) {
      matchedLines += 1;
      const userMatch = line.match(/user\s+(\d+)/);
      events.push({
        timestamp,
        level: "INFO",
        category: "pipeline",
        guild_id: null,
        user_id: userMatch ? userMatch[1] : null,
        stage: "dispatching_utterance",
        verdict: "sent_to_gemini",
        detail: line,
        raw: line,
      });
    }
  }

  return {
    available: matchedLines > 0,
    matched_lines: matchedLines,
    updated_at: events.length ? events[events.length - 1].timestamp : null,
    decryption_status: latestDaveState,
    streams: Array.from(streamMap.values()),
    windows,
    events,
  };
}

export function summarizeDiagnostics(payload) {
  const streams = Array.isArray(payload?.streams) ? payload.streams : [];
  const windows = Array.isArray(payload?.windows) ? payload.windows : [];
  const events = Array.isArray(payload?.events) ? payload.events : [];
  const status = payload?.decryption_status || null;

  let daveDecrypted = 0;
  let davePassthrough = 0;
  let daveDrops = 0;
  let sinkTotal = 0;
  let sinkValidAudio = 0;
  let sinkSilent = 0;
  let sinkInvalid = 0;
  const dropReasons = {};

  for (const stream of streams) {
    daveDecrypted += Number(stream.dave_decrypted_packets || 0);
    davePassthrough += Number(stream.dave_passthrough_packets || 0);
    sinkTotal += Number(stream.sink_packets_total || 0);
    sinkValidAudio += Number(stream.sink_packets_valid_audio || 0);
    sinkSilent += Number(stream.sink_packets_silent || 0);
    sinkInvalid += Number(stream.sink_packets_invalid || 0);
    for (const [reason, count] of Object.entries(stream.dave_dropped_packets || {})) {
      const n = Number(count || 0);
      daveDrops += n;
      dropReasons[reason] = (dropReasons[reason] || 0) + n;
    }
  }

  const latestWindow = windows.length ? windows[windows.length - 1] : null;
  let healthState = "awaiting";
  let healthLabel = "Awaiting Diagnostic Capture";
  let healthSummary = "No live bot session snapshot or imported console logs loaded yet.";

  if (status || streams.length || windows.length || events.length) {
    if (status && status.dave_protocol_version > 0 && (status.session_is_none || !status.session_ready)) {
      healthState = daveDrops > 0 ? "alert" : "warning";
      healthLabel = daveDrops > 0 ? "Dropping Packets (DAVE Unready)" : "DAVE Handshake Warmup";
      healthSummary = status.session_is_none
        ? "dave_session is None while DAVE protocol > 0; incoming packets cannot decrypt yet."
        : "dave_session exists but ready=False; waiting for MLS welcome/commit transition.";
    } else if (latestWindow && latestWindow.verdict === "dropped_before_sink_by_dave") {
      healthState = "alert";
      healthLabel = "Stream Dropped Before Sink";
      healthSummary = "Latest 30-second window recorded DAVE drops with zero packets reaching voice_input.py.";
    } else if (daveDrops > 0 && daveDecrypted === 0 && sinkValidAudio === 0) {
      healthState = "alert";
      healthLabel = "Decryption Drops Active";
      healthSummary = "Packets are being dropped in DAVE decryption before reaching audio synthesis.";
    } else if (sinkTotal > 0 && sinkValidAudio === 0 && sinkSilent > 0) {
      healthState = "warning";
      healthLabel = "Only Silent PCM Frames";
      healthSummary = "Packets reach voice_input.py, but all captured PCM samples have zero amplitude.";
    } else if (status && status.session_ready && !status.session_can_encrypt && status.dave_protocol_version > 0) {
      healthState = "warning";
      healthLabel = "Decrypt Ready · Outbound Encrypt Pending";
      healthSummary = "Inbound DAVE decryption is ready, waiting for execute_transition to enable outbound encryption.";
    } else {
      healthState = "nominal";
      healthLabel = "Decryption Active & Healthy";
      healthSummary = sinkValidAudio > 0
        ? "DAVE decryption is active and non-silent audio frames are reaching voice_input.py."
        : "DAVE session is ready for inbound decryption and outbound encryption.";
    }
  }

  return {
    daveDecrypted,
    davePassthrough,
    daveDrops,
    dropReasons,
    sinkTotal,
    sinkValidAudio,
    sinkSilent,
    sinkInvalid,
    latestWindow,
    healthState,
    healthLabel,
    healthSummary,
  };
}
