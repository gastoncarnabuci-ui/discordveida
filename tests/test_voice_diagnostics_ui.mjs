import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

import * as esbuild from "esbuild";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import {
  getPacificDateString,
  readBotStatus,
  readVoiceTelemetry,
  saveRemoteTelemetrySnapshot,
  validateRemoteTelemetryUrl,
  verifyTelemetryAuthHeader,
} from "../src/web/bot_status_helpers.mjs";
import {
  parseDiagnosticLogs,
  summarizeDiagnostics,
} from "../src/web/voice_diagnostics_parser.mjs";
import { renderVoiceDiagnosticsPage } from "../src/web/voice_diagnostics_ui.mjs";

test("parseDiagnosticLogs parses DAVE state, 30s windows, and PCM packet logs", () => {
  const sample = [
    "2026-11-29 01:56:46,001 INFO discord_bot.voice_state_monitor: TEMP_VOICE_STATE event=execute_transition:42 | connected=True listening=True conn_state=connected dave_v=1 session_is_none=False ready=True can_encrypt=True status=ACTIVE epoch=1 pending=[] users=2 has_key=True",
    "2026-11-29 01:56:46,088 INFO discord_bot.voice_packet_diag: TEMP_VOICE_DIAG guild=42 user=321 dave_decrypted=12 dave_passthrough=0 dave_drops={'session_not_ready': 1} sink_total=12 sink_valid_audio=10 sink_silent=2 sink_invalid=0 sink_playing_ignored=0 last_peak=1027 last_rms=811.76 stage=sink_receive valid_audio=True frame_bytes=3840",
    "2026-11-29 01:56:47,169 INFO discord_bot.voice_input: TEMP_RAW_PACKET_WINDOW guild=42 window_s=30.0 final=False sink_packets=12 sink_pcm_bytes=46080 raw_decrypted_payload_bytes=540 user_none_packets=0 users=[321] dave_decrypted_delta=12 dave_drops_delta=1 dave_drops_total={'session_not_ready': 1} verdict=stream_reached_sink",
  ].join("\n");

  const parsed = parseDiagnosticLogs(sample);
  assert.equal(parsed.available, true);
  assert.equal(parsed.matched_lines, 3);
  assert.equal(parsed.decryption_status?.session_ready, true);
  assert.equal(parsed.decryption_status?.session_can_encrypt, true);
  assert.equal(parsed.decryption_status?.dave_protocol_version, 1);
  assert.equal(parsed.streams.length, 1);
  assert.equal(parsed.streams[0].dave_decrypted_packets, 12);
  assert.equal(parsed.streams[0].sink_packets_valid_audio, 10);
  assert.deepEqual(parsed.streams[0].dave_dropped_packets, { session_not_ready: 1 });
  assert.equal(parsed.windows.length, 1);
  assert.equal(parsed.windows[0].verdict, "stream_reached_sink");

  const summary = summarizeDiagnostics(parsed);
  assert.equal(summary.healthState, "nominal");
  assert.equal(summary.daveDecrypted, 12);
  assert.equal(summary.daveDrops, 1);
  assert.equal(summary.sinkValidAudio, 10);
});

test("summarizeDiagnostics flags DAVE drops before sink", () => {
  const dropLogs = [
    "2026-11-29 01:57:00,001 WARNING discord.ext.voice_recv.opus: DIAG DAVE: session_is_none=False ready=False can_passthrough_exists=True passthrough=False member=1216940894733992000 silence=False has_data=True",
    "2026-11-29 01:57:30,001 INFO discord_bot.voice_input: TEMP_RAW_PACKET_WINDOW guild=42 window_s=30.0 final=False sink_packets=0 sink_pcm_bytes=0 raw_decrypted_payload_bytes=0 user_none_packets=0 users=[] dave_decrypted_delta=0 dave_drops_delta=5 dave_drops_total={'session_not_ready': 5} verdict=dropped_before_sink_by_dave",
  ].join("\n");

  const parsed = parseDiagnosticLogs(dropLogs);
  const summary = summarizeDiagnostics(parsed);
  assert.equal(summary.healthState, "alert");
  assert.equal(summary.latestWindow?.verdict, "dropped_before_sink_by_dave");
});

test("parseDiagnosticLogs returns empty state for unrecognized text", () => {
  const parsed = parseDiagnosticLogs("hello world\nno diagnostics here");
  assert.equal(parsed.available, false);
  assert.equal(parsed.matched_lines, 0);
});

test("readBotStatus computes quotas, Pacific date rollover, connection state, and redacts secrets", async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "veida-status-"));
  try {
    const fixedNow = new Date("2026-11-29T18:00:00.000Z");
    const todayLA = getPacificDateString(fixedNow);
    const quotaFile = path.join(tmpDir, "quota.json");
    const diagFile = path.join(tmpDir, "diag.json");
    const lockFile = path.join(tmpDir, "bot.lock");

    await fs.writeFile(
      quotaFile,
      JSON.stringify({ date: todayLA, text: 6, tts: 3 }),
      "utf8",
    );
    await fs.writeFile(
      diagFile,
      JSON.stringify({
        updated_at: "2026-11-29T17:59:45Z",
        decryption_status: {
          connected: true,
          listening: true,
          conn_state: "connected",
          guild_id: 42,
          channel_id: 99,
          session_ready: true,
          session_can_encrypt: true,
          dave_protocol_version: 1,
          session_epoch: 3,
          connected_user_count: 2,
          has_secret_key: true,
          has_ws: true,
        },
      }),
      "utf8",
    );
    await fs.writeFile(
      lockFile,
      JSON.stringify({ pid: process.pid, token_hash: "deadbeef_secret_hash" }),
      "utf8",
    );

    const status = await readBotStatus({
      rootDir: tmpDir,
      now: fixedNow,
      env: {
        GEMINI_QUOTA_FILE: quotaFile,
        VOICE_DIAG_FILE: diagFile,
        VOICE_TELEMETRY_FILE: path.join(tmpDir, "missing-telemetry.json"),
        BOT_LOCK_PATH: lockFile,
        GEMINI_MODEL: "gemini-3.1-flash-lite",
        GEMINI_TTS_MODEL: "gemini-3.8-flash-lite-tts",
        DAILY_TEXT_LIMIT: "20",
        DAILY_TTS_LIMIT: "10",
        GEMINI_TEXT_RPM_LIMIT: "5",
        GEMINI_TTS_RPM_LIMIT: "5",
        GEMINI_TEXT_INTERVAL_SECONDS: "35",
        GEMINI_TTS_INTERVAL_SECONDS: "40",
        DISCORD_BOT_TOKEN: "super-secret-discord-token",
        GEMINI_API_KEY: "super-secret-gemini-key",
        GEMINI_REACTIONS_API_KEY: "",
      },
    });

    assert.equal(status.connection.status, "voice_active");
    assert.equal(status.connection.label, "Voice Connected & Listening");
    assert.equal(status.connection.processRunning, true);
    assert.equal(status.dailyQuota.text.used, 6);
    assert.equal(status.dailyQuota.text.remaining, 14);
    assert.equal(status.dailyQuota.text.limit, 20);
    assert.equal(status.dailyQuota.tts.used, 3);
    assert.equal(status.dailyQuota.tts.remaining, 7);
    assert.equal(status.dailyQuota.tts.limit, 10);
    assert.equal(status.rateLimits.textRpmLimit, 5);
    assert.equal(status.rateLimits.ttsRpmLimit, 5);
    assert.equal(status.rateLimits.textIntervalSeconds, 35);
    assert.equal(status.rateLimits.ttsIntervalSeconds, 40);
    assert.deepEqual(status.credentials, {
      discordBotToken: true,
      geminiApiKey: true,
      geminiReactionsApiKey: false,
      voiceTelemetryToken: false,
    });

    const serialized = JSON.stringify(status);
    assert.equal(serialized.includes("super-secret-discord-token"), false);
    assert.equal(serialized.includes("super-secret-gemini-key"), false);
    assert.equal(serialized.includes("deadbeef_secret_hash"), false);

    // Stale Pacific date triggers zero-used rollover and missing diag/lock resolves offline
    await fs.writeFile(
      quotaFile,
      JSON.stringify({ date: "2020-01-01", text: 19, tts: 9 }),
      "utf8",
    );
    const rolledOver = await readBotStatus({
      rootDir: tmpDir,
      now: fixedNow,
      env: {
        GEMINI_QUOTA_FILE: quotaFile,
        VOICE_DIAG_FILE: path.join(tmpDir, "missing-diag.json"),
        VOICE_TELEMETRY_FILE: path.join(tmpDir, "missing-telemetry.json"),
        BOT_LOCK_PATH: path.join(tmpDir, "missing-lock.json"),
      },
    });
    assert.equal(rolledOver.connection.status, "offline");
    assert.equal(rolledOver.dailyQuota.text.used, 0);
    assert.equal(rolledOver.dailyQuota.text.remaining, 20);
    assert.equal(rolledOver.dailyQuota.tts.used, 0);
    assert.equal(rolledOver.dailyQuota.tts.remaining, 10);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

test("renderVoiceDiagnosticsPage outputs clean console HTML with Bot Status & Quota mount", () => {
  const initialBotStatus = {
    fetchedAt: "2026-11-29T18:00:00.000Z",
    connection: {
      status: "offline",
      label: "Bot Offline",
      processRunning: false,
      pid: null,
      voiceConnected: false,
      voiceListening: false,
      connState: "offline",
      guildId: null,
      channelId: null,
      daveReady: false,
      daveCanEncrypt: false,
      daveProtocolVersion: null,
      daveEpoch: null,
      connectedUsers: 0,
      hasSecretKey: false,
      hasWs: false,
      lastUpdatedAt: null,
    },
    dailyQuota: {
      dateLA: "2026-11-29",
      timezone: "America/Los_Angeles",
      quotaFilePresent: false,
      text: {
        model: "gemini-3.1-flash-lite",
        fallbackModel: "gemini-4-hydrogen",
        used: 0,
        limit: 20,
        remaining: 20,
        utilizationPct: 0,
      },
      tts: {
        model: "gemini-3.8-flash-lite-tts",
        fallbackModel: "gemini-3.8-flash-tts",
        voice: "Charon",
        used: 0,
        limit: 10,
        remaining: 10,
        utilizationPct: 0,
      },
    },
    rateLimits: {
      textRpmLimit: 5,
      ttsRpmLimit: 5,
      textIntervalSeconds: 35,
      ttsIntervalSeconds: 35,
      reactionRpmLimit: 10,
      reactionCooldownSeconds: 8,
    },
    envConfig: {
      textModel: "gemini-3.1-flash-lite",
      textFallbackModel: "gemini-4-hydrogen",
      ttsModel: "gemini-3.8-flash-lite-tts",
      ttsFallbackModel: "gemini-3.8-flash-tts",
      ttsVoice: "Charon",
      reactionProvider: "decisions",
      ttsCacheEnabled: true,
      voicePriorityPauseReactions: true,
    },
    credentials: {
      discordBotToken: false,
      geminiApiKey: false,
      geminiReactionsApiKey: false,
    },
  };

  const html = renderVoiceDiagnosticsPage({
    commands: [{ name: "/escuchar", description: "Activa escucha <test>" }],
    envStatus: [["DISCORD_BOT_TOKEN", false]],
    runtimeConfig: [["GEMINI_MODEL", "gemini-3.1-flash-lite"]],
    initialBotStatus,
  });
  assert.match(html, /V\.E\.I\.D\.A Voice Console/);
  assert.match(html, /Bot Status &amp; Quota/);
  assert.match(html, /Overview &amp; Decryption/);
  assert.match(html, /Packet Logs/);
  assert.match(html, /Free-Tier Models &amp; Interval Pacing/);
  assert.match(html, /\/api\/voice-diagnostics/);
  assert.match(html, /\/assets\/bot_status_dashboard\.js/);
  assert.equal(html.includes("window.alert"), false);
  assert.equal(html.includes("window.open"), false);

  const match = html.match(/<script id="bot-config-json" type="application\/json">([\s\S]*?)<\/script>/);
  assert.ok(match, "Expected #bot-config-json script tag");
  const parsedConfig = JSON.parse(match[1]);
  assert.equal(parsedConfig.commands[0].name, "/escuchar");
  assert.equal(parsedConfig.commands[0].description, "Activa escucha <test>");
  assert.deepEqual(parsedConfig.runtimeConfig, [["GEMINI_MODEL", "gemini-3.1-flash-lite"]]);
  assert.equal(parsedConfig.initialBotStatus.dailyQuota.text.remaining, 20);
});

test("BotStatusDashboard renders real-time connection, rate limits, and remaining daily quotas", async () => {
  const tmpDir = await fs.mkdtemp(path.resolve("tests/.tmp-ssr-"));
  try {
    const outFile = path.join(tmpDir, "BotStatusDashboard.mjs");
    await esbuild.build({
      entryPoints: [path.resolve("src/web/BotStatusDashboard.tsx")],
      outfile: outFile,
      bundle: true,
      platform: "node",
      format: "esm",
      external: ["react"],
      jsx: "automatic",
    });

    const mod = await import(pathToFileURL(outFile).href);
    const BotStatusDashboard = mod.BotStatusDashboard || mod.default;
    const sampleSnapshot = {
      fetchedAt: "2026-11-29T18:00:00.000Z",
      connection: {
        status: "voice_active",
        label: "Voice Connected & Listening",
        processRunning: true,
        pid: 4242,
        voiceConnected: true,
        voiceListening: true,
        connState: "connected",
        guildId: 42,
        channelId: 99,
        daveReady: true,
        daveCanEncrypt: true,
        daveProtocolVersion: 1,
        daveEpoch: "3",
        connectedUsers: 2,
        hasSecretKey: true,
        hasWs: true,
        lastUpdatedAt: "2026-11-29T17:59:45Z",
      },
      dailyQuota: {
        dateLA: "2026-11-29",
        timezone: "America/Los_Angeles",
        quotaFilePresent: true,
        text: {
          model: "gemini-3.1-flash-lite",
          fallbackModel: "gemini-4-hydrogen",
          used: 6,
          limit: 20,
          remaining: 14,
          utilizationPct: 30,
        },
        tts: {
          model: "gemini-3.8-flash-lite-tts",
          fallbackModel: "gemini-3.8-flash-tts",
          voice: "Charon",
          used: 3,
          limit: 10,
          remaining: 7,
          utilizationPct: 30,
        },
      },
      rateLimits: {
        textRpmLimit: 5,
        ttsRpmLimit: 5,
        textIntervalSeconds: 35,
        ttsIntervalSeconds: 35,
        reactionRpmLimit: 10,
        reactionCooldownSeconds: 8,
      },
      envConfig: {
        textModel: "gemini-3.1-flash-lite",
        textFallbackModel: "gemini-4-hydrogen",
        ttsModel: "gemini-3.8-flash-lite-tts",
        ttsFallbackModel: "gemini-3.8-flash-tts",
        ttsVoice: "Charon",
        reactionProvider: "decisions",
        ttsCacheEnabled: true,
        voicePriorityPauseReactions: true,
      },
      credentials: {
        discordBotToken: true,
        geminiApiKey: true,
        geminiReactionsApiKey: false,
        voiceTelemetryToken: true,
      },
    };

    const markup = renderToStaticMarkup(
      React.createElement(BotStatusDashboard, { initialData: sampleSnapshot }),
    );
    assert.match(markup, /Voice Connected &amp; Listening/);
    assert.match(markup, /14 \/ 20/);
    assert.match(markup, /7 \/ 10/);
    assert.match(markup, /5 \/ 5 RPM/);
    assert.match(markup, /gemini-3\.1-flash-lite/);
    assert.match(markup, /gemini-3\.8-flash-lite-tts/);
    assert.match(markup, /35s/);
    assert.match(markup, /role="progressbar"/);
    assert.match(markup, /Remote Telemetry &amp; Discord Voice Gateway/);
    assert.match(markup, /DAVE E2EE Readiness/);
    assert.match(markup, /Connected Voice Users/);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

test("verifyTelemetryAuthHeader, validateRemoteTelemetryUrl, and remote push telemetry behave securely", async () => {
  assert.equal(verifyTelemetryAuthHeader("Bearer abc", {}).status, 503);
  assert.equal(verifyTelemetryAuthHeader("", { VOICE_TELEMETRY_TOKEN: "top-secret" }).status, 401);
  assert.equal(verifyTelemetryAuthHeader("Bearer wrong", { VOICE_TELEMETRY_TOKEN: "top-secret" }).status, 401);
  assert.equal(verifyTelemetryAuthHeader("Bearer top-secret", { VOICE_TELEMETRY_TOKEN: "top-secret" }).ok, true);

  assert.equal(validateRemoteTelemetryUrl("https://bot.example.com/voice-telemetry"), "https://bot.example.com/voice-telemetry");
  assert.equal(validateRemoteTelemetryUrl("http://127.0.0.1:8080/voice-telemetry"), null);
  assert.equal(validateRemoteTelemetryUrl("http://169.254.169.254/latest/meta-data"), null);
  assert.equal(validateRemoteTelemetryUrl("http://10.0.0.12/voice-telemetry"), null);
  assert.equal(validateRemoteTelemetryUrl("http://localhost:9000/voice-telemetry"), null);
  assert.equal(validateRemoteTelemetryUrl("ftp://bot.example.com/voice-telemetry"), null);

  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "veida-remote-telemetry-"));
  try {
    const fixedNow = new Date("2026-11-29T18:00:00.000Z");
    const todayLA = getPacificDateString(fixedNow);
    const telemetryFile = path.join(tmpDir, "remote_voice_telemetry.json");

    await saveRemoteTelemetrySnapshot(
      {
        updated_at: "2026-11-29T17:59:55.000Z",
        remote_server: {
          bot_online: true,
          bot_user_id: "999",
          host: "replit-prod-1",
          pid: 3120,
          uptime_seconds: 125.4,
          guilds_count: 2,
        },
        voice_gateway: {
          connected: true,
          listening: true,
          conn_state: "connected",
          has_ws: true,
          has_secret_key: true,
          guild_id: "42",
          channel_id: "88",
          voice_latency_ms: 38.2,
          gateway_latency_ms: 29.5,
        },
        dave: {
          protocol_version: 1,
          downgraded: false,
          session_is_none: false,
          session_ready: true,
          session_can_encrypt: true,
          session_status: "ACTIVE",
          session_epoch: "5",
          pending_transitions: [],
        },
        connected_user_count: 3,
        channel_member_count: 4,
        daily_quota: {
          date: todayLA,
          text: 4,
          tts: 2,
          text_limit: 20,
          tts_limit: 10,
        },
      },
      {
        rootDir: tmpDir,
        env: { VOICE_TELEMETRY_FILE: telemetryFile },
        now: new Date("2026-11-29T17:59:56.000Z"),
      },
    );

    const fresh = await readVoiceTelemetry({
      rootDir: tmpDir,
      env: { VOICE_TELEMETRY_FILE: telemetryFile, VOICE_TELEMETRY_STALE_SECONDS: "30" },
      now: fixedNow,
    });
    assert.equal(fresh.source, "remote_push");
    assert.equal(fresh.isStale, false);
    assert.equal(fresh.voiceGateway.connected, true);
    assert.equal(fresh.voiceGateway.connState, "connected");
    assert.equal(fresh.dave.sessionReady, true);
    assert.equal(fresh.dave.sessionCanEncrypt, true);
    assert.equal(fresh.connectedUserCount, 3);
    assert.equal(fresh.remoteServer.host, "replit-prod-1");

    const status = await readBotStatus({
      rootDir: tmpDir,
      env: {
        VOICE_TELEMETRY_FILE: telemetryFile,
        VOICE_TELEMETRY_TOKEN: "secret-token",
        VOICE_DIAG_FILE: path.join(tmpDir, "missing-diag.json"),
        BOT_LOCK_PATH: path.join(tmpDir, "missing-lock.json"),
        GEMINI_QUOTA_FILE: path.join(tmpDir, "missing-quota.json"),
      },
      now: fixedNow,
    });
    assert.equal(status.connection.status, "voice_active");
    assert.equal(status.connection.telemetrySource, "remote_push");
    assert.equal(status.connection.connectedUsers, 3);
    assert.equal(status.dailyQuota.text.used, 4);
    assert.equal(status.dailyQuota.text.remaining, 16);
    assert.equal(status.dailyQuota.tts.used, 2);
    assert.equal(status.dailyQuota.tts.remaining, 8);
    assert.equal(status.credentials.voiceTelemetryToken, true);

    const stale = await readVoiceTelemetry({
      rootDir: tmpDir,
      env: { VOICE_TELEMETRY_FILE: telemetryFile, VOICE_TELEMETRY_STALE_SECONDS: "30" },
      now: new Date("2026-11-29T18:02:00.000Z"),
    });
    assert.equal(stale.isStale, true);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
