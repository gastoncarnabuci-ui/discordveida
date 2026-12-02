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
  formatHistoryExport,
  readBotHistory,
} from "../src/web/bot_history_helpers.mjs";
import {
  getPacificDateString,
  readBotStatus,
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
    assert.match(markup, /Live Connection &amp; Voice Gateway Runtime/);
    assert.match(markup, /DAVE E2EE Decrypt/);
    assert.match(markup, /Connected Voice Users/);
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

test("readBotHistory aggregates snapshot, daily diary by date, replit.md, ETag GitHub fallback, and exports", async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "veida-history-"));
  try {
    const diaryDir = path.join(tmpDir, "data", "diary");
    await fs.mkdir(diaryDir, { recursive: true });
    await fs.writeFile(
      path.join(tmpDir, "replit.md"),
      "# Discord Answer Bot\n\n## Pendientes\n- Resolver DAVE\n- Historial persistente\n",
      "utf8",
    );
    await fs.writeFile(
      path.join(diaryDir, "2026-12-01.md"),
      [
        "# Bitácora diaria — 2026-12-01",
        "",
        "- Estado inicial: `engaged` (Energía 85/100 · Irritación 10/100)",
        "- Origen de arranque: `nuevo_dia`",
        "",
        "## Reglas y notas activas",
        "- user_id=202 · policy=temp_ignore · until=2026-12-01T12:00:00 · note=Spam repetido",
        "",
        "## Registro cronológico",
        "- [10:15:00] **interaction** · mode=canned · mood=engaged (E:88/I:8) · user=Gaston (101) — \"hola\" -> \"Hola humano.\"",
        "",
      ].join("\n"),
      "utf8",
    );
    await fs.writeFile(
      path.join(tmpDir, "data", "bot_history_snapshot.json"),
      JSON.stringify({
        updated_at: "2026-12-01T18:00:00Z",
        current_mood: {
          mood: "engaged",
          energy: 88,
          irritation: 8,
          trigger_reason: "Conversación activa por voz",
        },
        totals: {
          users: 1,
          conversations: 2,
          voice_turns: 1,
          text_turns: 1,
          saved_quota_turns: 1,
          ignored_turns: 0,
          insults: 0,
        },
        top_interlocutors: [
          {
            user_id: "101",
            display_name: "Gaston",
            text_count: 1,
            voice_count: 1,
            total_interactions: 2,
            insult_count: 0,
            reaction_count: 1,
            ignored_count: 0,
            last_channel: "55",
            first_seen_at: "2026-12-01T17:00:00Z",
            last_seen_at: "2026-12-01T18:00:00Z",
            affinity_score: 5,
            behavior_policy: "normal",
            policy_until: "",
            behavior_note: "",
          },
        ],
        recent_conversations: [
          {
            id: 1,
            user_id: "101",
            display_name: "Gaston",
            channel_id: "55",
            source: "canned",
            response_mode: "canned",
            user_input: "hola",
            bot_reply: "Hola humano.",
            mood_at_reply: "engaged",
            model_used: "",
            created_at: "2026-12-01T18:00:00Z",
          },
        ],
        mood_events: [],
        diary: {
          today_date: "2026-12-01",
          available_dates: ["2026-12-01"],
          active_policies: [{ user_id: "202", policy: "temp_ignore", until: "", note: "Spam repetido" }],
        },
      }),
      "utf8",
    );

    let githubCalls = 0;
    const mockGithubFetch = async (_url, opts) => {
      githubCalls += 1;
      if (opts?.headers?.["If-None-Match"] === '"etag-1"') {
        return { status: 304, ok: false, headers: { get: () => '"etag-1"' } };
      }
      return {
        status: 200,
        ok: true,
        headers: { get: () => '"etag-1"' },
        json: async () => [
          {
            sha: "abc1234567",
            commit: { author: { name: "Gaston", date: "2026-12-01T17:50:00Z" }, message: "feat: diary" },
          },
        ],
      };
    };

    const t0 = new Date("2026-12-01T18:00:00Z");
    const history = await readBotHistory({
      rootDir: tmpDir,
      env: { GITHUB_REPO: "gaston/veida-bot" },
      date: "2026-12-01",
      now: t0,
      gitReader: async () => ({ available: false, commits: [], source: "none", note: "" }),
      githubFetcher: mockGithubFetch,
    });

    assert.equal(history.currentMood.mood, "engaged");
    assert.equal(history.topInterlocutors[0].display_name, "Gaston");
    assert.equal(history.diary.selected.entries.length, 1);
    assert.equal(history.diary.selected.entries[0].response_mode, "canned");
    assert.equal(history.replit.pendingItems.length, 2);
    assert.equal(history.git.commits.length, 1);
    assert.equal(githubCalls, 1);

    // 16m later -> ETag 304 reuses cache with 0 quota consumed
    const tLater = new Date("2026-12-01T18:16:00Z");
    const history304 = await readBotHistory({
      rootDir: tmpDir,
      env: { GITHUB_REPO: "gaston/veida-bot" },
      date: "2026-12-01",
      now: tLater,
      gitReader: async () => ({ available: false, commits: [], source: "none", note: "" }),
      githubFetcher: mockGithubFetch,
    });
    assert.equal(history304.git.source, "github_etag_304");
    assert.equal(history304.git.commits[0].sha, "abc1234");

    const mdExport = formatHistoryExport({ history, format: "markdown" });
    assert.match(mdExport.body, /Top Interlocutors/);
    assert.match(mdExport.body, /Daily Diary \(2026-12-01\)/);
    assert.match(mdExport.body, /abc1234/);

    const outDir = await fs.mkdtemp(path.resolve("tests/.tmp-ssr-history-"));
    try {
      const outFile = path.join(outDir, "BotStatusDashboard.mjs");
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
      const sampleStatus = await readBotStatus({ rootDir: tmpDir, now: t0, env: {} });
      const html = renderToStaticMarkup(
        React.createElement(BotStatusDashboard, {
          initialData: sampleStatus,
          initialHistory: history,
        }),
      );
      assert.match(html, /Mood, Daily Diary &amp; Social Pulse/);
      assert.match(html, /Top Interlocutors &amp; Behavior Policies/);
      assert.match(html, /Bitácora Diaria · 2026-12-01\.md/);
      assert.match(html, /Gaston/);
      assert.match(html, /Export Markdown/);
    } finally {
      await fs.rm(outDir, { recursive: true, force: true });
    }
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});

