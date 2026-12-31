# Archive-Rclone

A serverless **Archive.org → Rclone** transfer bot powered by **Cloudflare Workers** and **GitHub Actions**. Send an Archive.org link to your Telegram bot, pick a file format and destination `rclone` remote via inline buttons, and track live transfer progress as files stream through a GitHub Actions runner directly to your cloud storage.

## Features

- **Serverless architecture**: Runs the Telegram webhook on a Cloudflare Worker (`worker.js`) and executes downloads/uploads on GitHub Actions (`archive.yml` + `run_transfer.py`) with no dedicated VPS required.
- **Interactive Telegram UI**: Browse available formats with file counts, choose a destination `rclone` remote, and manage active jobs using inline buttons.
- **Live progress reporting**: Displays a single editable MLTB-style HTML status message with progress bar, processed/total size, transfer speed, elapsed time, ETA, `rclone` version, uploaded count, and runner CPU/RAM/free disk stats. Updates are rate-limited to every `2.5` seconds to avoid Telegram `429` flood limits.
- **Optional Cloudflare D1 duplicate detection**: Tracks transfer history (`started`, `done`, `failed`, `cancelled`) and warns you before re-downloading an item/format/remote combination.
- **Disk-safe streaming & retries**: Streams files in 1 MB chunks with a configurable size cap (default 10 GB), uploads each file with `rclone copyto`, retries failed files up to 3 times with backoff, and deletes each local file immediately after upload.
- **Automatic cleanup**: Removes `/tmp/rclone.conf` and `/tmp/archive_dl` after every run and prunes previous completed workflow runs (`if: always()`).
- **Manual workflow dispatch**: Can also be triggered directly from the GitHub Actions tab without Telegram.
- **Security & validation**: Enforces a Telegram user ID allowlist, verifies webhook secrets on all protected endpoints, validates Archive.org hostnames across redirect hops, restricts file sources (`original`, `derivative`, `metadata`), blocks path traversal, and locks `rclone.conf` permissions to `600`.

## Repository Structure

```text
.
├── .github/
│   └── workflows/
│       └── archive.yml    # GitHub Actions workflow (repository_dispatch & workflow_dispatch)
├── LICENSE                # MIT License
├── run_transfer.py        # Stream downloader, rclone uploader, and Telegram progress reporter
└── worker.js              # Cloudflare Worker handling Telegram bot webhook and optional D1 tracking
```

## How It Works

1. You send `/download https://archive.org/details/<identifier>` to the Telegram bot.
2. The Cloudflare Worker validates your user ID and the URL, fetches metadata from `https://archive.org/metadata/<identifier>`, and replies with inline buttons for `ALL` or individual file formats.
3. After you choose a format, the Worker lists your configured `RCLONE_REMOTES`.
4. If Cloudflare D1 (`DB`) is bound, the Worker checks whether the same `(identifier, format, remote)` already has status `done` or `started` and asks for confirmation before continuing.
5. The Worker triggers GitHub's `repository_dispatch` API with event type `archive-transfer`.
6. GitHub Actions installs `requests` and `rclone`, decodes `RCLONE_CONF_B64` into `/tmp/rclone.conf`, and runs `run_transfer.py`.
7. `run_transfer.py` downloads each matching file from `archive.org`, uploads it to `<remote>:Archive/<identifier>/<filename>`, deletes the temporary file, edits the Telegram progress message, and optionally calls `POST /api/done` on the Worker to update D1.

## Prerequisites

- A GitHub repository containing this code (with GitHub Actions enabled).
- A GitHub Personal Access Token (PAT) with `repo` / Actions read and write permissions.
- A Telegram bot token from `@BotFather` and your numeric Telegram user ID.
- A Cloudflare account (Workers, plus optional D1 database).
- A working `rclone.conf` file configured with your destination remote(s).

## Setup Guide

### 1. Configure GitHub Repository Secrets

In your GitHub repository, go to **Settings → Secrets and variables → Actions** and add:

| Secret Name | Required | Description |
| --- | --- | --- |
| `RCLONE_CONF_B64` | Yes | Base64-encoded contents of your `rclone.conf` file. |
| `BOT_TOKEN` | Recommended | Telegram bot token from `@BotFather` (needed for live progress messages). |
| `WORKER_URL` | Optional | Base URL of your deployed Cloudflare Worker (e.g., `https://archive-rclone.<subdomain>.workers.dev`) for `/api/done` callbacks. |
| `WEBHOOK_SECRET` | Optional | Must match the Worker's `WEBHOOK_SECRET` to authenticate `/api/done` callbacks. |

Encode your `rclone.conf` on Linux/macOS:

```bash
base64 -w 0 ~/.config/rclone/rclone.conf
```

On macOS (BSD `base64`), omit `-w 0`:

```bash
base64 -i ~/.config/rclone/rclone.conf | tr -d '\n'
```

### 2. Optional: Set Up Cloudflare D1 for Duplicate Detection

If you want duplicate transfer warnings and status tracking, create a Cloudflare D1 database, bind it to your Worker as `DB`, and run the following SQL in the D1 Console:

```sql
CREATE TABLE IF NOT EXISTS transfers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  identifier TEXT NOT NULL,
  format TEXT NOT NULL,
  remote TEXT NOT NULL,
  status TEXT NOT NULL,
  chat_id TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at TEXT
);
```

*(Schema derived from the SQL queries in `worker.js`.)*

### 3. Deploy the Cloudflare Worker

Deploy `worker.js` to Cloudflare Workers and configure the following environment variables / secrets:

| Variable / Secret | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Telegram bot token from `@BotFather`. |
| `WEBHOOK_SECRET` | Yes | Random secret string used to verify Telegram webhooks, `/set-webhook`, and `/api/done`. |
| `ALLOWED_USER_IDS` | Yes | Comma-separated numeric Telegram user IDs allowed to use the bot (e.g., `1961299034`). If empty, all requests are denied. |
| `GITHUB_TOKEN` | Yes | GitHub PAT with `repo` / Actions read and write permissions. |
| `GITHUB_REPO` | Yes | Target repository slug (e.g., `rgraves0/archive-rclone`). |
| `RCLONE_REMOTES` | Optional | Comma-separated `rclone` remote names shown in the bot menu (e.g., `thazaw.dev,SharedDrive`). Defaults to `onedrive`. |
| `DB` | Optional | Cloudflare D1 binding name for duplicate detection. |

### 4. Register the Telegram Webhook

Open the following URL in your browser (replace the placeholders with your deployed Worker URL and secret):

```text
https://<your-worker-url>/set-webhook?secret=<WEBHOOK_SECRET>
```

A successful response returns Telegram's JSON confirmation with `"ok": true`.

## Bot Commands

| Command | Description |
| --- | --- |
| `/start`, `/help` | Display usage instructions and available commands. |
| `/download <archive.org URL>` | Fetch metadata for an item, pick a format and remote, and start the transfer. |
| `/cancel` | List active or queued GitHub Actions runs (up to 8) with inline cancel buttons. |
| `/c_<run_id>` | Request cancellation for a specific GitHub Actions run ID. |
| `/c_latest` | Request cancellation for the latest active GitHub Actions run. |

## Manual GitHub Actions Trigger

You can also start a transfer from **Actions → Archive to Rclone → Run workflow** using these inputs:

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `identifier` | Yes | — | Archive.org item identifier (e.g., `my-item-id`). |
| `format` | No | `ALL` | Exact format name from Archive.org metadata, or `ALL`. |
| `remote` | Yes | — | `rclone` remote name defined in `rclone.conf` (e.g., `thazaw.dev`). |
| `chat_id` | No | `""` | Optional Telegram `chat_id` for live progress notifications. |

Files are uploaded to:

```text
<remote>:Archive/<identifier>/<filename>
```

## Worker API Endpoints

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/` | None | Health check (`Archive-Rclone Worker is running.`). |
| `GET` | `/set-webhook?secret=...` | Query `secret` | Registers the Telegram webhook with `allowed_updates: ["message", "callback_query"]`. |
| `POST` | `/webhook` | `X-Telegram-Bot-Api-Secret-Token` | Receives Telegram messages and inline button callbacks. |
| `POST` | `/api/done` | `X-Webhook-Secret` or query `secret` | Callback from `run_transfer.py` to update transfer status (`done` / `failed`) in D1. |

## Transfer Script Configuration

`archive.yml` passes these environment variables to `run_transfer.py`:

| Variable | Default | Description |
| --- | --- | --- |
| `ARCHIVE_IDENTIFIER` | `""` | Archive.org item identifier. |
| `SELECTED_FORMAT` | `ALL` | Metadata file format filter or `ALL`. |
| `RCLONE_REMOTE` | `""` | Destination `rclone` remote name. |
| `CHAT_ID` | `""` | Telegram chat ID for status edits. |
| `RCLONE_CONFIG_PATH` | `/tmp/rclone.conf` | Path to the decoded `rclone` config file. |
| `TEMP_DOWNLOAD_DIR` | `/tmp/archive_dl` | Temporary working directory for downloaded files. |
| `MAX_FILE_BYTES` | `10737418240` | Maximum allowed size per file in bytes (10 GB). |

### Exit Codes

- `0` — All matching files transferred successfully (or no matching files found).
- `1` — Invalid identifier/remote, missing `rclone.conf`, or metadata fetch error.
- `2` — Completed with one or more failed files.

## Workflow Behavior Notes

- **Concurrency**: Transfers are grouped by `archive-<identifier>` with `cancel-in-progress: false`, so duplicate runs for the same item wait instead of cancelling each other.
- **Timeout**: Each GitHub Actions job runs with `timeout-minutes: 350`.
- **Upload tuning**: `rclone copyto` runs with `--drive-chunk-size 16M --retries 3 --low-level-retries 5`.
- **Run history cleanup**: At the end of every run, the workflow deletes previous completed runs (up to 100 returned by the GitHub API) using `github.token` (`actions: write`).

## License

MIT License — Copyright (c) 2025 Ryan. See [LICENSE](https://www.google.com/search?q=LICENSE) for details.
