import { execFile } from "node:child_process";
import fs from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";

import { getPacificDateString } from "./bot_status_helpers.mjs";

const execFileAsync = promisify(execFile);
const DATE_FILE_RE = /^(\d{4}-\d{2}-\d{2})\.md$/;
const DIARY_ENTRY_RE =
  /^- \[(\d{2}:\d{2}:\d{2})\] \*\*([a-z_]+)\*\* · mode=([^·\n]+?) · mood=([a-z_]+) \(E:(\d+)\/I:(\d+)\)(?: · user=([^\n]*?))? — ([^\n]+)$/;
const DIARY_RULE_RE =
  /^- user_id=([^\s·]+) · policy=([a-z_]+)(?: · until=([^\s·]+))?(?: · note=(.+))?$/;
const GITHUB_CACHE_TTL_MS = 15 * 60 * 1000;

async function readTextIfExists(filePath) {
  try {
    return await fs.readFile(filePath, "utf8");
  } catch (error) {
    if (error && error.code === "ENOENT") return null;
    throw error;
  }
}

async function readJsonIfExists(filePath) {
  const raw = await readTextIfExists(filePath);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function parseDiaryMarkdown(raw, dateStr = "") {
  if (!raw) {
    return {
      exists: false,
      date: dateStr,
      mood: "sarcastic_calm",
      energy: 78,
      irritation: 14,
      origin: "",
      rules: [],
      entries: [],
      rawMarkdown: "",
    };
  }

  let mood = "sarcastic_calm";
  let energy = 78;
  let irritation = 14;
  let origin = "";
  const rules = [];
  const entries = [];

  for (const rawLine of raw.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;

    const initMatch = line.match(
      /Estado inicial:\s*`([^`]+)`\s*\(Energía\s*(\d+)\/100\s*·\s*Irritación\s*(\d+)\/100\)/,
    );
    if (initMatch) {
      mood = initMatch[1].trim();
      energy = Number.parseInt(initMatch[2], 10);
      irritation = Number.parseInt(initMatch[3], 10);
      continue;
    }

    const originMatch = line.match(/Origen de arranque:\s*`([^`]+)`/);
    if (originMatch) {
      origin = originMatch[1].trim();
      continue;
    }

    const ruleMatch = line.match(DIARY_RULE_RE);
    if (ruleMatch) {
      rules.push({
        user_id: ruleMatch[1],
        policy: ruleMatch[2],
        until: (ruleMatch[3] || "").trim(),
        note: (ruleMatch[4] || "").trim(),
      });
      continue;
    }

    const entryMatch = line.match(DIARY_ENTRY_RE);
    if (entryMatch) {
      const [, time, entryType, mode, mName, mEnergy, mIrr, userPart, summaryRaw] = entryMatch;
      energy = Number.parseInt(mEnergy, 10);
      irritation = Number.parseInt(mIrr, 10);
      mood = mName.trim();

      let summary = summaryRaw.trim();
      let behaviorNote = "";
      const noteIdx = summary.lastIndexOf(" [nota: ");
      if (noteIdx >= 0 && summary.endsWith("]")) {
        behaviorNote = summary.slice(noteIdx + 8, -1).trim();
        summary = summary.slice(0, noteIdx).trim();
      }

      let userId = "";
      let displayName = "";
      if (userPart) {
        const uMatch = userPart.trim().match(/^(.*?)\s*\(([^)]+)\)$/);
        if (uMatch) {
          displayName = uMatch[1].trim();
          userId = uMatch[2].trim();
        } else {
          displayName = userPart.trim();
        }
      }

      entries.push({
        time,
        entry_type: entryType,
        response_mode: mode.trim(),
        mood,
        energy,
        irritation,
        user_id: userId,
        display_name: displayName,
        summary,
        behavior_note: behaviorNote,
      });
    }
  }

  return {
    exists: true,
    date: dateStr,
    mood,
    energy,
    irritation,
    origin,
    rules,
    entries,
    rawMarkdown: raw,
  };
}

export function parseReplitMarkdown(raw) {
  if (!raw) {
    return {
      present: false,
      title: "",
      sections: [],
      pendingItems: [],
    };
  }
  const lines = raw.split(/\r?\n/);
  let title = "";
  const sections = [];
  let currentSection = null;
  const pendingItems = [];

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("# ") && !title) {
      title = trimmed.slice(2).trim();
      continue;
    }
    if (trimmed.startsWith("## ")) {
      currentSection = {
        heading: trimmed.slice(3).trim(),
        items: [],
      };
      sections.push(currentSection);
      continue;
    }
    if (trimmed.startsWith("- ")) {
      const item = trimmed.slice(2).trim();
      if (currentSection) {
        currentSection.items.push(item);
        if (currentSection.heading.toLowerCase().includes("pendient")) {
          pendingItems.push(item);
        }
      }
    }
  }

  return {
    present: true,
    title: title || "replit.md",
    sections,
    pendingItems,
  };
}

async function readLocalGitCommits(rootDir) {
  try {
    const { stdout } = await execFileAsync(
      "git",
      ["log", "-n", "20", "--pretty=format:%H%x1f%an%x1f%ad%x1f%s", "--date=iso-strict"],
      { cwd: rootDir, timeout: 2500 },
    );
    const commits = String(stdout || "")
      .split(/\r?\n/)
      .filter(Boolean)
      .map((line) => {
        const [sha, author, date, message] = line.split("\x1f");
        return {
          sha: (sha || "").slice(0, 7),
          author: author || "",
          date: date || "",
          message: message || "",
          source: "local_git",
        };
      });
    return { available: commits.length > 0, commits, source: "local_git", note: "" };
  } catch {
    return { available: false, commits: [], source: "none", note: "" };
  }
}

async function readCachedGitHubCommits({
  rootDir,
  repoSlug,
  nowMs,
  fetchFn = typeof fetch === "function" ? fetch : null,
  token = "",
}) {
  const cleanRepo = String(repoSlug || "").trim();
  if (!cleanRepo || !cleanRepo.includes("/")) {
    return { available: false, commits: [], source: "none", note: "" };
  }

  const cachePath = path.resolve(rootDir, "data/github_commits_cache.json");
  const cached = (await readJsonIfExists(cachePath)) || {};
  const isFresh =
    cached.repo === cleanRepo &&
    Array.isArray(cached.commits) &&
    Number.isFinite(cached.fetchedAtMs) &&
    nowMs - cached.fetchedAtMs < GITHUB_CACHE_TTL_MS;

  if (isFresh) {
    return {
      available: cached.commits.length > 0,
      commits: cached.commits,
      source: "github_cached",
      note: "Cached free-tier GitHub REST feed (15m TTL)",
    };
  }

  if (!fetchFn) {
    return {
      available: Array.isArray(cached.commits) && cached.commits.length > 0,
      commits: Array.isArray(cached.commits) ? cached.commits : [],
      source: "github_cached",
      note: "Offline cache",
    };
  }

  const headers = {
    Accept: "application/vnd.github+json",
    "User-Agent": "VEIDA-History-Bridge",
  };
  if (cached.repo === cleanRepo && cached.etag) {
    headers["If-None-Match"] = String(cached.etag);
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  try {
    const resp = await fetchFn(
      `https://api.github.com/repos/${cleanRepo}/commits?per_page=15`,
      { headers },
    );
    if (resp.status === 304 && Array.isArray(cached.commits)) {
      const updated = { ...cached, repo: cleanRepo, fetchedAtMs: nowMs };
      await fs.mkdir(path.dirname(cachePath), { recursive: true });
      await fs.writeFile(cachePath, JSON.stringify(updated, null, 2), "utf8");
      return {
        available: cached.commits.length > 0,
        commits: cached.commits,
        source: "github_etag_304",
        note: "GitHub ETag 304 (0 free-tier API quota consumed)",
      };
    }
    if (!resp.ok) {
      return {
        available: Array.isArray(cached.commits) && cached.commits.length > 0,
        commits: Array.isArray(cached.commits) ? cached.commits : [],
        source: "github_cached",
        note: `GitHub API HTTP ${resp.status}; using cached commits`,
      };
    }
    const rawList = await resp.json();
    const commits = Array.isArray(rawList)
      ? rawList.map((item) => ({
          sha: String(item?.sha || "").slice(0, 7),
          author: String(item?.commit?.author?.name || item?.author?.login || ""),
          date: String(item?.commit?.author?.date || ""),
          message: String(item?.commit?.message || "").split(/\r?\n/)[0],
          source: "github_rest",
        }))
      : [];
    const nextCache = {
      repo: cleanRepo,
      etag: resp.headers?.get?.("etag") || "",
      fetchedAtMs: nowMs,
      commits,
    };
    await fs.mkdir(path.dirname(cachePath), { recursive: true });
    await fs.writeFile(cachePath, JSON.stringify(nextCache, null, 2), "utf8");
    return {
      available: commits.length > 0,
      commits,
      source: "github_rest",
      note: "Synced via GitHub free-tier REST API",
    };
  } catch {
    return {
      available: Array.isArray(cached.commits) && cached.commits.length > 0,
      commits: Array.isArray(cached.commits) ? cached.commits : [],
      source: "github_cached",
      note: "GitHub unreachable; using local cache",
    };
  }
}

export async function readBotHistory({
  rootDir,
  env = process.env,
  date = "",
  now = new Date(),
  gitReader = null,
  githubFetcher = null,
} = {}) {
  const baseDir = rootDir || process.cwd();
  const snapshotPath = path.resolve(
    baseDir,
    env.BOT_HISTORY_SNAPSHOT || "data/bot_history_snapshot.json",
  );
  const diaryDir = path.resolve(baseDir, env.BOT_DIARY_DIR || "data/diary");
  const replitMdPath = path.resolve(baseDir, "replit.md");
  const insultsPath = path.resolve(baseDir, env.INSULTS_LOG_FILE || "data/insults_log.json");

  const snapshot = (await readJsonIfExists(snapshotPath)) || null;
  const replitMdRaw = await readTextIfExists(replitMdPath);
  const insultsRaw = await readJsonIfExists(insultsPath);

  let availableDates = [];
  try {
    const dirEntries = await fs.readdir(diaryDir, { withFileTypes: true });
    availableDates = dirEntries
      .filter((entry) => entry.isFile())
      .map((entry) => entry.name.match(DATE_FILE_RE)?.[1] || "")
      .filter(Boolean)
      .sort()
      .reverse();
  } catch (error) {
    if (!error || error.code !== "ENOENT") throw error;
  }

  const todayFallback = snapshot?.diary?.today_date || getPacificDateString(now);
  const requestedDate = /^\d{4}-\d{2}-\d{2}$/.test(String(date || "").trim())
    ? String(date).trim()
    : "";
  const selectedDate =
    requestedDate ||
    (availableDates.includes(todayFallback) ? todayFallback : availableDates[0] || todayFallback);

  const selectedDiaryRaw = await readTextIfExists(path.join(diaryDir, `${selectedDate}.md`));
  const selectedDiary = parseDiaryMarkdown(selectedDiaryRaw, selectedDate);

  const replitHistory = parseReplitMarkdown(replitMdRaw);
  const gitResult = gitReader
    ? await gitReader(baseDir)
    : await readLocalGitCommits(baseDir);

  let gitHistory = gitResult;
  if ((!gitHistory.commits || gitHistory.commits.length === 0) && env.GITHUB_REPO) {
    gitHistory = await readCachedGitHubCommits({
      rootDir: baseDir,
      repoSlug: env.GITHUB_REPO,
      nowMs: now.getTime(),
      fetchFn: githubFetcher || (typeof fetch === "function" ? fetch : null),
      token: env.GITHUB_TOKEN || "",
    });
  }

  const currentMood = snapshot?.current_mood || {
    mood: selectedDiary.mood || "sarcastic_calm",
    energy: selectedDiary.energy ?? 78,
    irritation: selectedDiary.irritation ?? 14,
    trigger_reason: selectedDiary.exists
      ? "Recovered from daily diary file"
      : "No runtime activity captured yet",
    updated_at: snapshot?.updated_at || null,
  };

  return {
    fetchedAt: now.toISOString(),
    snapshotPresent: Boolean(snapshot),
    updatedAt: snapshot?.updated_at || null,
    currentMood,
    totals: snapshot?.totals || {
      users: 0,
      conversations: 0,
      voice_turns: 0,
      text_turns: 0,
      saved_quota_turns: 0,
      ignored_turns: 0,
      insults: Array.isArray(insultsRaw?.insults) ? insultsRaw.insults.length : 0,
    },
    topInterlocutors: Array.isArray(snapshot?.top_interlocutors)
      ? snapshot.top_interlocutors
      : [],
    recentConversations: Array.isArray(snapshot?.recent_conversations)
      ? snapshot.recent_conversations
      : [],
    moodEvents: Array.isArray(snapshot?.mood_events) ? snapshot.mood_events : [],
    diary: {
      todayDate: todayFallback,
      selectedDate,
      availableDates,
      activePolicies: Array.isArray(snapshot?.diary?.active_policies)
        ? snapshot.diary.active_policies
        : selectedDiary.rules,
      selected: selectedDiary,
    },
    replit: replitHistory,
    git: gitHistory,
    legacyInsults: Array.isArray(insultsRaw?.insults) ? insultsRaw.insults : [],
  };
}

export function formatHistoryExport({ history, format = "markdown" }) {
  if (String(format).toLowerCase() === "json") {
    return {
      contentType: "application/json; charset=utf-8",
      extension: "json",
      body: JSON.stringify(history, null, 2),
    };
  }

  const lines = [
    `# V.E.I.D.A — Portable History & Replit Sync`,
    `- Exported at: ${history.fetchedAt}`,
    `- Current Mood: \`${history.currentMood?.mood || "sarcastic_calm"}\` (Energy ${history.currentMood?.energy ?? 0}/100 · Irritation ${history.currentMood?.irritation ?? 0}/100)`,
    `- Trigger: ${history.currentMood?.trigger_reason || "—"}`,
    `- Totals: ${history.totals?.conversations ?? 0} conversations (${history.totals?.text_turns ?? 0} text · ${history.totals?.voice_turns ?? 0} voice · ${history.totals?.saved_quota_turns ?? 0} free-cached · ${history.totals?.ignored_turns ?? 0} ignored)`,
    "",
    "## Top Interlocutors",
  ];

  if (!history.topInterlocutors?.length) {
    lines.push("- No recorded interlocutors yet.");
  } else {
    for (const u of history.topInterlocutors.slice(0, 15)) {
      lines.push(
        `- **${u.display_name}** (\`${u.user_id}\`) · total=${u.total_interactions} (text=${u.text_count}, voice=${u.voice_count}, insults=${u.insult_count}, policy=${u.behavior_policy}, affinity=${u.affinity_score})`,
      );
    }
  }

  lines.push("", `## Daily Diary (${history.diary?.selectedDate || "—"})`);
  if (history.diary?.selected?.rawMarkdown) {
    lines.push(history.diary.selected.rawMarkdown.trim());
  } else {
    lines.push("- No daily diary file found for this date yet.");
  }

  lines.push("", "## Recent Conversations");
  if (!history.recentConversations?.length) {
    lines.push("- No recorded conversations yet.");
  } else {
    for (const c of history.recentConversations.slice(0, 20)) {
      lines.push(
        `- [${c.created_at}] **${c.display_name || c.user_id}** (${c.source} · ${c.response_mode} · mood=${c.mood_at_reply}): "${c.user_input}" -> "${c.bot_reply}"`,
      );
    }
  }

  lines.push("", "## Replit & Git Context");
  if (history.replit?.pendingItems?.length) {
    lines.push("### Pending in replit.md");
    for (const item of history.replit.pendingItems) {
      lines.push(`- ${item}`);
    }
  }
  if (history.git?.commits?.length) {
    lines.push("### Recent Git Commits");
    for (const commit of history.git.commits.slice(0, 15)) {
      lines.push(`- \`${commit.sha}\` ${commit.date} · ${commit.author}: ${commit.message}`);
    }
  } else {
    lines.push("- No local `.git` commits or cached `GITHUB_REPO` feed available.");
  }

  return {
    contentType: "text/markdown; charset=utf-8",
    extension: "md",
    body: lines.join("\n") + "\n",
  };
}
