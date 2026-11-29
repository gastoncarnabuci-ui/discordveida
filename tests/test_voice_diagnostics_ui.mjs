import assert from "node:assert/strict";
import test from "node:test";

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

test("renderVoiceDiagnosticsPage outputs clean console HTML without alert or open", () => {
  const html = renderVoiceDiagnosticsPage({
    commands: [{ name: "/escuchar", description: "Activa escucha <test>" }],
    envStatus: [["DISCORD_BOT_TOKEN", false]],
  });
  assert.match(html, /V\.E\.I\.D\.A Voice Console/);
  assert.match(html, /Overview &amp; Decryption/);
  assert.match(html, /Packet Logs/);
  assert.match(html, /\/api\/voice-diagnostics/);
  assert.equal(html.includes("window.alert"), false);
  assert.equal(html.includes("window.open"), false);

  const match = html.match(/<script id="bot-config-json" type="application\/json">([\s\S]*?)<\/script>/);
  assert.ok(match, "Expected #bot-config-json script tag");
  const parsedConfig = JSON.parse(match[1]);
  assert.equal(parsedConfig.commands[0].name, "/escuchar");
  assert.equal(parsedConfig.commands[0].description, "Activa escucha <test>");
});
