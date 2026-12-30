/**
 * Archive.org -> Rclone Telegram Bot (Cloudflare Worker + GitHub Actions)
 *
 * Required Env Vars / Secrets:
 *   BOT_TOKEN         Telegram Bot Token (from @BotFather)
 *   WEBHOOK_SECRET    Random string to verify Telegram webhook & /api/done
 *   ALLOWED_USER_IDS  Comma-separated Telegram user IDs (e.g. "1961299034")
 *   GITHUB_TOKEN      GitHub PAT (needs repo / Actions read & write)
 *   GITHUB_REPO       Target repo slug (e.g. "rgraves0/archive-rclone")
 *   RCLONE_REMOTES    Comma-separated remote names (e.g. "thazaw.dev,SharedDrive")
 *
 * Optional Cloudflare D1 Binding:
 *   DB                D1 database for duplicate detection (table: transfers)
 *
 * Endpoints:
 *   POST /webhook                 Telegram webhook receiver
 *   POST /api/done                Callback from run_transfer.py to update D1 status
 *   GET  /set-webhook?secret=...  One-click webhook registration
 *   GET  /                        Health check
 */

const IDENTIFIER_RE = /^[A-Za-z0-9._-]{1,256}$/;
const REMOTE_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const ALLOWED_SOURCES = new Set(["original", "derivative", "metadata"]);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return new Response("Archive-Rclone Worker is running.", {
        headers: { "content-type": "text/plain; charset=utf-8" },
      });
    }

    if (request.method === "GET" && url.pathname === "/set-webhook") {
      if (!env.WEBHOOK_SECRET || url.searchParams.get("secret") !== env.WEBHOOK_SECRET) {
        return new Response("Unauthorized", { status: 401 });
      }
      const webhookUrl = `${url.origin}/webhook`;
      const res = await tgCall(env.BOT_TOKEN, "setWebhook", {
        url: webhookUrl,
        secret_token: env.WEBHOOK_SECRET,
        allowed_updates: ["message", "callback_query"],
      });
      return new Response(JSON.stringify(res, null, 2), {
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }

    // Optional callback from run_transfer.py to update D1 transfer status
    if (request.method === "POST" && url.pathname === "/api/done") {
      const secret =
        request.headers.get("X-Webhook-Secret") || url.searchParams.get("secret") || "";
      if (!env.WEBHOOK_SECRET || secret !== env.WEBHOOK_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }
      if (!env.DB) {
        return new Response(JSON.stringify({ ok: true, skipped: "no DB binding" }), {
          headers: { "content-type": "application/json; charset=utf-8" },
        });
      }
      try {
        const body = await request.json();
        const identifier = String(body.identifier || "").trim();
        const format = String(body.format || "ALL").trim();
        const remote = String(body.remote || "").trim();
        const status = body.status === "done" ? "done" : "failed";
        if (IDENTIFIER_RE.test(identifier) && REMOTE_NAME_RE.test(remote)) {
          await env.DB.prepare(
            `UPDATE transfers
             SET status = ?1, finished_at = datetime('now')
             WHERE id = (
               SELECT id FROM transfers
               WHERE identifier = ?2 AND format = ?3 AND remote = ?4
               ORDER BY id DESC LIMIT 1
             )`
          )
            .bind(status, identifier, format, remote)
            .run();
        }
        return new Response(JSON.stringify({ ok: true }), {
          headers: { "content-type": "application/json; charset=utf-8" },
        });
      } catch (err) {
        return new Response(JSON.stringify({ ok: false, error: String(err) }), {
          status: 400,
          headers: { "content-type": "application/json; charset=utf-8" },
        });
      }
    }

    if (request.method === "POST" && url.pathname === "/webhook") {
      if (env.WEBHOOK_SECRET) {
        const headerSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
        if (headerSecret !== env.WEBHOOK_SECRET) {
          return new Response("Forbidden", { status: 403 });
        }
      }

      let update;
      try {
        update = await request.json();
      } catch {
        return new Response("Bad Request", { status: 400 });
      }

      try {
        if (update.message) {
          await handleMessage(update.message, env);
        } else if (update.callback_query) {
          await handleCallback(update.callback_query, env);
        }
      } catch (err) {
        console.error("Update error:", err);
      }

      return new Response("OK", { status: 200 });
    }

    return new Response("Not Found", { status: 404 });
  },
};

function getAllowedUsers(env) {
  return new Set(
    String(env.ALLOWED_USER_IDS || "")
      .split(",")
      .map((s) => s.trim())
      .filter((s) => /^\d+$/.test(s))
  );
}

function getRemotes(env) {
  const list = String(env.RCLONE_REMOTES || "onedrive")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => REMOTE_NAME_RE.test(s));
  return list.length > 0 ? list : ["onedrive"];
}

function isAuthorized(userId, env) {
  const allowed = getAllowedUsers(env);
  if (allowed.size === 0) return false;
  return allowed.has(String(userId));
}

function parseArchiveUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    return null;
  }

  const host = parsed.hostname.toLowerCase().replace(/^www\./, "");
  if (
    (parsed.protocol !== "http:" && parsed.protocol !== "https:") ||
    !(host === "archive.org" || host.endsWith(".archive.org"))
  ) {
    return null;
  }

  const parts = parsed.pathname.split("/").filter(Boolean);
  let raw = null;
  if (parts.length >= 2 && parts[0] === "details") {
    raw = parts[1];
  } else if (parts.length >= 1) {
    raw = parts[parts.length - 1];
  }

  if (!raw || !IDENTIFIER_RE.test(raw)) return null;
  return raw;
}

async function tgCall(botToken, method, payload) {
  const resp = await fetch(`https://api.telegram.org/bot${botToken}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  return resp.json();
}

function ghHeaders(env) {
  return {
    Authorization: `Bearer ${env.GITHUB_TOKEN}`,
    Accept: "application/vnd.github+json",
    "User-Agent": "Archive-Rclone-CF-Worker",
    "X-GitHub-Api-Version": "2022-11-28",
    "content-type": "application/json",
  };
}

function findButtonLabel(replyMarkup, targetData) {
  const rows = replyMarkup?.inline_keyboard || [];
  for (const row of rows) {
    for (const btn of row) {
      if (btn.callback_data === targetData) {
        return btn.text || "";
      }
    }
  }
  return "";
}

function extractField(text, label) {
  const rx = new RegExp(`^${label}:\\s*(.+)$`, "m");
  const m = String(text || "").match(rx);
  return m ? m[1].trim() : "";
}

async function findActiveRuns(env) {
  const resp = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/runs?event=repository_dispatch&per_page=10`,
    { headers: ghHeaders(env) }
  );
  if (!resp.ok) return [];
  const data = await resp.json();
  const activeStatuses = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);
  return (data.workflow_runs || []).filter((r) => activeStatuses.has(r.status));
}

async function cancelRun(env, runId) {
  const resp = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/runs/${runId}/cancel`,
    { method: "POST", headers: ghHeaders(env) }
  );
  return resp.status;
}

async function checkDuplicate(env, identifier, format, remote) {
  if (!env.DB) return null;
  try {
    return await env.DB.prepare(
      `SELECT id, status, created_at FROM transfers
       WHERE identifier = ?1 AND format = ?2 AND remote = ?3
         AND status IN ('done', 'started')
       ORDER BY id DESC LIMIT 1`
    )
      .bind(identifier, format, remote)
      .first();
  } catch (err) {
    console.error("D1 lookup error:", err);
    return null;
  }
}

async function recordTransferStart(env, identifier, format, remote, chatId) {
  if (!env.DB) return;
  try {
    await env.DB.prepare(
      `INSERT INTO transfers (identifier, format, remote, status, chat_id)
       VALUES (?1, ?2, ?3, 'started', ?4)`
    )
      .bind(identifier, format, remote, String(chatId))
      .run();
  } catch (err) {
    console.error("D1 insert error:", err);
  }
}

async function markCancelledInD1(env, identifier, format, remote) {
  if (!env.DB || !identifier) return;
  try {
    await env.DB.prepare(
      `UPDATE transfers
       SET status = 'cancelled', finished_at = datetime('now')
       WHERE id = (
         SELECT id FROM transfers
         WHERE identifier = ?1 AND format = ?2 AND remote = ?3 AND status = 'started'
         ORDER BY id DESC LIMIT 1
       )`
    )
      .bind(identifier, format, remote)
      .run();
  } catch (err) {
    console.error("D1 cancel update error:", err);
  }
}

async function dispatchTransfer(env, chatId, messageId, ident, selectedFormat, remote) {
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) {
    await tgCall(env.BOT_TOKEN, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      text: "❌ Missing GITHUB_TOKEN or GITHUB_REPO in Worker env vars.",
    });
    return;
  }

  const ghResp = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/dispatches`,
    {
      method: "POST",
      headers: ghHeaders(env),
      body: JSON.stringify({
        event_type: "archive-transfer",
        client_payload: {
          identifier: ident,
          format: selectedFormat,
          remote,
          chat_id: String(chatId),
        },
      }),
    }
  );

  if (!ghResp.ok) {
    const errText = (await ghResp.text()).slice(0, 300);
    await tgCall(env.BOT_TOKEN, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      text: `❌ GitHub dispatch failed (HTTP ${ghResp.status}):\n${errText}`,
    });
    return;
  }

  await recordTransferStart(env, ident, selectedFormat, remote, chatId);

  await tgCall(env.BOT_TOKEN, "editMessageText", {
    chat_id: chatId,
    message_id: messageId,
    text:
      `🚀 Transfer started on GitHub Actions!\n` +
      `Item: ${ident}\n` +
      `Format: ${selectedFormat}\n` +
      `Remote: ${remote}\n\n` +
      `Logs: https://github.com/${env.GITHUB_REPO}/actions`,
    disable_web_page_preview: true,
  });
}

async function handleMessage(message, env) {
  const chatId = message.chat?.id;
  const userId = message.from?.id;
  const text = (message.text || "").trim();
  if (!chatId || !userId || !text) return;

  if (!isAuthorized(userId, env)) {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: "⛔ You are not authorized to use this bot.",
    });
    return;
  }

  const [cmdRaw, ...args] = text.split(/\s+/);
  const cmd = cmdRaw.split("@")[0].toLowerCase();

  if (cmd === "/start" || cmd === "/help") {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text:
        "Archive.org → Rclone Bot (Serverless)\n\n" +
        "Commands:\n" +
        "/download https://archive.org/details/<identifier>\n" +
        "/cancel — View & cancel running GitHub Actions jobs",
    });
    return;
  }

  // Clickable MLTB-style stop command: /c_<run_id> or /c_latest
  if (/^\/c_(\d+|latest)$/.test(cmd)) {
    const target = cmd.slice(3);
    let runId = null;
    if (target === "latest") {
      const runs = await findActiveRuns(env);
      if (runs.length > 0) runId = runs[0].id;
    } else {
      runId = target;
    }
    if (!runId) {
      await tgCall(env.BOT_TOKEN, "sendMessage", {
        chat_id: chatId,
        text: "⚠️ No active GitHub Actions run found to cancel.",
      });
      return;
    }
    const status = await cancelRun(env, runId);
    if (status === 202 || status === 200) {
      await tgCall(env.BOT_TOKEN, "sendMessage", {
        chat_id: chatId,
        text: `🛑 Cancel requested for run #${runId}`,
      });
    } else {
      await tgCall(env.BOT_TOKEN, "sendMessage", {
        chat_id: chatId,
        text: `❌ Could not cancel run #${runId} (GitHub HTTP ${status}).`,
      });
    }
    return;
  }

  if (cmd === "/cancel") {
    const runs = await findActiveRuns(env);
    if (runs.length === 0) {
      await tgCall(env.BOT_TOKEN, "sendMessage", {
        chat_id: chatId,
        text: "✅ No running or queued transfers right now.",
      });
      return;
    }

    const buttons = runs.slice(0, 8).map((r) => [
      {
        text: `🛑 Cancel #${r.run_number} (${r.status})`,
        callback_data: `stop:${r.id}`,
      },
    ]);
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: `Active GitHub Actions transfers (${runs.length}):\nTap a job to cancel:`,
      reply_markup: { inline_keyboard: buttons },
    });
    return;
  }

  if (cmd !== "/download") return;

  if (args.length < 1) {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: "Usage: /download https://archive.org/details/<identifier>",
    });
    return;
  }

  const ident = parseArchiveUrl(args[0]);
  if (!ident) {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: "❌ Invalid archive.org URL.",
    });
    return;
  }

  const metaResp = await fetch(`https://archive.org/metadata/${encodeURIComponent(ident)}`);
  if (!metaResp.ok) {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: `❌ Failed to fetch metadata (HTTP ${metaResp.status}).`,
    });
    return;
  }

  const meta = await metaResp.json();
  const counts = new Map();
  let totalFiles = 0;

  for (const f of meta.files || []) {
    const name = f?.name;
    if (!name || typeof name !== "string") continue;
    if (name.includes("..") || name.startsWith("/")) continue;
    const source = f?.source || "";
    if (source && !ALLOWED_SOURCES.has(source)) continue;

    const fmt = String(f.format || f["format-label"] || "Unknown").trim();
    counts.set(fmt, (counts.get(fmt) || 0) + 1);
    totalFiles += 1;
  }

  if (totalFiles === 0) {
    await tgCall(env.BOT_TOKEN, "sendMessage", {
      chat_id: chatId,
      text: `⚠️ No downloadable files found for: ${ident}`,
    });
    return;
  }

  const sortedFormats = [...counts.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  const buttons = [
    [{ text: `ALL (${totalFiles} files)`, callback_data: "f:ALL" }],
    ...sortedFormats.map(([fmt, count], idx) => [
      { text: `${fmt} (${count} files)`, callback_data: `f:${idx}` },
    ]),
    [{ text: "✖ Cancel", callback_data: "cancel" }],
  ];

  await tgCall(env.BOT_TOKEN, "sendMessage", {
    chat_id: chatId,
    text:
      `📦 Archive Item\n` +
      `Item: ${ident}\n` +
      `Total files: ${totalFiles}\n\n` +
      `Choose a format:`,
    reply_markup: { inline_keyboard: buttons },
  });
}

async function handleCallback(cq, env) {
  const cqId = cq.id;
  const userId = cq.from?.id;
  const data = String(cq.data || "");
  const msg = cq.message;
  const chatId = msg?.chat?.id;
  const messageId = msg?.message_id;

  if (!userId || !isAuthorized(userId, env)) {
    await tgCall(env.BOT_TOKEN, "answerCallbackQuery", {
      callback_query_id: cqId,
      text: "⛔ Not authorized.",
      show_alert: true,
    });
    return;
  }

  await tgCall(env.BOT_TOKEN, "answerCallbackQuery", { callback_query_id: cqId });
  if (!chatId || !messageId) return;

  if (data === "cancel") {
    await tgCall(env.BOT_TOKEN, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      text: "✖ Operation cancelled.",
    });
    return;
  }

  // Cancel a running/queued GitHub Actions workflow run
  if (data.startsWith("stop:")) {
    const target = data.slice(5);
    let runId = null;

    if (target === "latest") {
      const runs = await findActiveRuns(env);
      if (runs.length > 0) runId = runs[0].id;
    } else if (/^\d+$/.test(target)) {
      runId = target;
    }

    if (!runId) {
      await tgCall(env.BOT_TOKEN, "editMessageText", {
        chat_id: chatId,
        message_id: messageId,
        text: "⚠️ No active GitHub Actions run found to cancel (it may have already finished).",
      });
      return;
    }

    const status = await cancelRun(env, runId);
    const ident = extractField(msg.text, "Item");
    const fmt = extractField(msg.text, "Format") || "ALL";
    const remote = extractField(msg.text, "Remote");

    if (status === 202 || status === 200) {
      await markCancelledInD1(env, ident, fmt, remote);
      await tgCall(env.BOT_TOKEN, "editMessageText", {
        chat_id: chatId,
        message_id: messageId,
        text:
          `🛑 Cancel requested for run #${runId}\n` +
          (ident ? `Item: ${ident}\n` : "") +
          `Logs: https://github.com/${env.GITHUB_REPO}/actions`,
        disable_web_page_preview: true,
      });
    } else {
      await tgCall(env.BOT_TOKEN, "editMessageText", {
        chat_id: chatId,
        message_id: messageId,
        text: `❌ Could not cancel run #${runId} (GitHub HTTP ${status}).`,
      });
    }
    return;
  }

  // Step 1: User picked a format -> show remote choices
  if (data.startsWith("f:")) {
    const ident = extractField(msg.text, "Item");
    if (!IDENTIFIER_RE.test(ident)) {
      await tgCall(env.BOT_TOKEN, "editMessageText", {
        chat_id: chatId,
        message_id: messageId,
        text: "❌ Could not read item identifier. Please send /download again.",
      });
      return;
    }

    let selectedFormat = "ALL";
    if (data !== "f:ALL") {
      const label = findButtonLabel(msg.reply_markup, data);
      selectedFormat = label.replace(/\s*\(\d+\s+files\)$/, "").trim() || "ALL";
    }

    const remotes = getRemotes(env);
    const buttons = [
      ...remotes.map((r, idx) => [{ text: `☁️ ${r}`, callback_data: `r:${idx}` }]),
      [{ text: "✖ Cancel", callback_data: "cancel" }],
    ];

    await tgCall(env.BOT_TOKEN, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      text:
        `📦 Archive Item\n` +
        `Item: ${ident}\n` +
        `Format: ${selectedFormat}\n\n` +
        `Choose destination remote:`,
      reply_markup: { inline_keyboard: buttons },
    });
    return;
  }

  // Step 2: User picked a remote -> optional D1 duplicate check -> dispatch
  if (data.startsWith("r:") || data.startsWith("force:")) {
    const isForce = data.startsWith("force:");
    const idx = Number(isForce ? data.slice(6) : data.slice(2));
    const ident = extractField(msg.text, "Item");
    const selectedFormat = extractField(msg.text, "Format") || "ALL";
    const remotes = getRemotes(env);
    const remote = remotes[idx];

    if (!IDENTIFIER_RE.test(ident) || !remote) {
      await tgCall(env.BOT_TOKEN, "editMessageText", {
        chat_id: chatId,
        message_id: messageId,
        text: "❌ Invalid selection. Please send /download again.",
      });
      return;
    }

    if (!isForce) {
      const dup = await checkDuplicate(env, ident, selectedFormat, remote);
      if (dup) {
        const label = dup.status === "done" ? "Already uploaded" : "Already started";
        await tgCall(env.BOT_TOKEN, "editMessageText", {
          chat_id: chatId,
          message_id: messageId,
          text:
            `⚠️ ${label}!\n` +
            `Item: ${ident}\n` +
            `Format: ${selectedFormat}\n` +
            `Remote: ${remote}\n` +
            `Time: ${dup.created_at} UTC\n\n` +
            `Do you want to download it again?`,
          reply_markup: {
            inline_keyboard: [
              [{ text: "🔄 Download Again", callback_data: `force:${idx}` }],
              [{ text: "✖ Cancel", callback_data: "cancel" }],
            ],
          },
        });
        return;
      }
    }

    await dispatchTransfer(env, chatId, messageId, ident, selectedFormat, remote);
  }
}
