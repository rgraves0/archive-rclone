import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import quote, urljoin, urlparse

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# ── Configuration (from GitHub Actions env / secrets) ─────────────────────────
ARCHIVE_METADATA_URL = "https://archive.org/metadata/{identifier}"
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._\-]{1,256}$")
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
ALLOWED_SOURCES = {"original", "derivative", "metadata"}
ALLOWED_HOST = "archive.org"
MAX_REDIRECTS = 5

IDENT = os.environ.get("ARCHIVE_IDENTIFIER", "").strip()
SELECTED_FORMAT = os.environ.get("SELECTED_FORMAT", "ALL").strip()
REMOTE = os.environ.get("RCLONE_REMOTE", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
RCLONE_CONFIG_PATH = os.environ.get("RCLONE_CONFIG_PATH", "/tmp/rclone.conf")
TEMP_DIR = pathlib.Path(os.environ.get("TEMP_DOWNLOAD_DIR", "/tmp/archive_dl")).resolve()
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 ** 3)))  # 10 GB default
WORKER_URL = os.environ.get("WORKER_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()

PROGRESS_INTERVAL = 2.5  # seconds between Telegram message edits (avoids 429 flood)


def validate_identifier(identifier: str) -> str:
    if not IDENTIFIER_RE.match(identifier):
        raise ValueError(f"Invalid archive.org identifier: {identifier!r}")
    return identifier


def validate_remote(remote_name: str) -> str:
    if not REMOTE_NAME_RE.match(remote_name):
        raise ValueError(f"Invalid rclone remote name: {remote_name!r}")
    return remote_name


def validate_archive_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if parsed.scheme not in ("http", "https") or not (
        host == ALLOWED_HOST or host.endswith(f".{ALLOWED_HOST}")
    ):
        raise ValueError(f"Blocked non-archive.org URL: {url!r}")
    return url


def safe_child_path(base: pathlib.Path, untrusted_name: str) -> pathlib.Path:
    if "\x00" in untrusted_name or untrusted_name.startswith("/"):
        raise ValueError(f"Unsafe filename: {untrusted_name!r}")
    candidate = (base / untrusted_name).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError(f"Path traversal detected: {untrusted_name!r}")
    return candidate


def fmt_bytes(num_bytes: int | float) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def fmt_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def make_bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "🟩" * filled + "⬜" * (width - filled)


def short_name(name: str, limit: int = 42) -> str:
    base = name.split("/")[-1] if "/" in name else name
    return base if len(base) <= limit else base[: limit - 3] + "..."


class TelegramProgress:
    """Single editable Telegram status message with rate-limited updates."""

    def __init__(self, bot_token: str, chat_id: str) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.message_id: int | None = None
        self._last_edit = 0.0
        self._last_text = ""

    def _post(self, method: str, payload: dict) -> dict | None:
        if not self.bot_token or not self.chat_id:
            return None
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{self.bot_token}/{method}",
                json=payload,
                timeout=15,
            )
            if not resp.ok:
                logger.warning("Telegram %s failed: %s %s", method, resp.status_code, resp.text)
                return None
            return resp.json()
        except Exception as exc:
            logger.warning("Telegram %s error: %s", method, exc)
            return None

    def send(self, text: str) -> None:
        clean = text[:4096]
        data = self._post(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": clean,
                "disable_web_page_preview": True,
            },
        )
        if data and data.get("ok"):
            self.message_id = data["result"]["message_id"]
            self._last_edit = time.monotonic()
            self._last_text = clean

    def update(self, text: str, force: bool = False) -> None:
        clean = text[:4096]
        if not self.message_id:
            self.send(clean)
            return
        if clean == self._last_text:
            return
        now = time.monotonic()
        if not force and (now - self._last_edit) < PROGRESS_INTERVAL:
            return
        res = self._post(
            "editMessageText",
            {
                "chat_id": self.chat_id,
                "message_id": self.message_id,
                "text": clean,
                "disable_web_page_preview": True,
            },
        )
        if res is not None:
            self._last_edit = now
            self._last_text = clean


def notify_worker_done(status: str) -> None:
    """Optionally notify the Cloudflare Worker /api/done endpoint to update D1."""
    if not WORKER_URL or not WEBHOOK_SECRET:
        return
    try:
        resp = requests.post(
            f"{WORKER_URL}/api/done",
            headers={
                "X-Webhook-Secret": WEBHOOK_SECRET,
                "content-type": "application/json",
            },
            json={
                "identifier": IDENT,
                "format": SELECTED_FORMAT,
                "remote": REMOTE,
                "status": status,
            },
            timeout=15,
        )
        if not resp.ok:
            logger.warning("Worker /api/done callback failed: %s %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.warning("Worker /api/done callback error: %s", exc)


def fetch_metadata(identifier: str) -> dict:
    validate_identifier(identifier)
    url = ARCHIVE_METADATA_URL.format(identifier=identifier)
    validate_archive_url(url)
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.json()


def list_files(meta: dict, selected_format: str) -> list[dict]:
    files: list[dict] = []
    for f in meta.get("files", []):
        name = f.get("name")
        if not name or not isinstance(name, str):
            continue
        if ".." in name or name.startswith("/"):
            continue
        source = f.get("source", "")
        if source and source not in ALLOWED_SOURCES:
            continue
        fmt = f.get("format") or f.get("format-label") or "Unknown"
        if selected_format and selected_format != "ALL" and fmt != selected_format:
            continue
        raw_size = f.get("size")
        size_int = int(raw_size) if str(raw_size).isdigit() else 0
        files.append({"name": name, "format": fmt, "size": size_int})
    return files


def open_archive_stream(url: str) -> requests.Response:
    """Follow redirects manually so every hop is validated against archive.org."""
    current = validate_archive_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        resp = requests.get(current, stream=True, timeout=60, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location")
            resp.close()
            if not location:
                raise RuntimeError("Redirect missing Location header.")
            current = validate_archive_url(urljoin(current, location))
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("Too many redirects while fetching file.")


def stream_download(
    url: str,
    dest: pathlib.Path,
    max_bytes: int = MAX_FILE_BYTES,
    on_progress=None,
) -> int:
    with open_archive_stream(url) as resp:
        content_length = resp.headers.get("Content-Length")
        total_bytes = int(content_length) if (content_length and content_length.isdigit()) else 0
        if total_bytes > max_bytes:
            raise RuntimeError(
                f"File too large ({total_bytes / 1024**3:.2f} GB > "
                f"{max_bytes / 1024**3:.2f} GB limit)"
            )

        dest.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"File exceeded {max_bytes / 1024**3:.2f} GB limit — aborted."
                    )
                fh.write(chunk)
                if on_progress:
                    on_progress(written, total_bytes)
        return written


def rclone_copyto(local_path: pathlib.Path, remote_dest: str, config_path: str) -> None:
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        raise FileNotFoundError("rclone binary not found in PATH.")

    cmd = [
        rclone_bin,
        "copyto",
        str(local_path),
        remote_dest,
        "--config",
        config_path,
        "--drive-chunk-size",
        "16M",
        "--retries",
        "3",
        "--low-level-retries",
        "5",
    ]
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"rclone failed: {(result.stderr or result.stdout).strip()[:1000]}")


def render_progress(
    stage_emoji: str,
    stage_label: str,
    ident: str,
    fmt: str,
    idx: int,
    total: int,
    ok_count: int,
    filename: str,
    remote_base: str,
    elapsed: float,
    file_done: int = 0,
    file_total: int = 0,
    done_bytes: int = 0,
) -> str:
    overall_pct = (ok_count / total) * 100.0 if total else 0.0
    if file_total > 0:
        file_pct = (file_done / file_total) * 100.0
        file_line = f"📦 {fmt_bytes(file_done)} / {fmt_bytes(file_total)} ({file_pct:.0f}%)"
    elif file_done > 0:
        file_line = f"📦 {fmt_bytes(file_done)}"
    else:
        file_line = "⏳ Preparing..."

    return (
        f"{stage_emoji} {stage_label} [{idx}/{total}]\n"
        f"{make_bar(overall_pct)} {overall_pct:.0f}%\n\n"
        f"📁 Item: {ident}\n"
        f"🎵 Format: {fmt}\n"
        f"📄 File: {short_name(filename)}\n"
        f"{file_line}\n"
        f"☁️ Dest: {remote_base}\n"
        f"⏱ Elapsed: {fmt_duration(elapsed)} | Total: {fmt_bytes(done_bytes)}"
    )


def main() -> int:
    tg = TelegramProgress(BOT_TOKEN, CHAT_ID)
    started_at = time.monotonic()

    try:
        validate_identifier(IDENT)
        validate_remote(REMOTE)
    except ValueError as exc:
        logger.error("Invalid input: %s", exc)
        tg.send(f"❌ Transfer aborted: {exc}")
        return 1

    if not pathlib.Path(RCLONE_CONFIG_PATH).is_file():
        msg = f"rclone config not found at {RCLONE_CONFIG_PATH}"
        logger.error(msg)
        tg.send(f"❌ {msg}")
        return 1

    logger.info("Fetching metadata for %s (format=%s)", IDENT, SELECTED_FORMAT)
    try:
        meta = fetch_metadata(IDENT)
        files = list_files(meta, SELECTED_FORMAT)
    except Exception as exc:
        logger.exception("Metadata fetch failed")
        tg.send(f"❌ Failed to fetch metadata for {IDENT}: {exc}")
        return 1

    if not files:
        tg.send(f"⚠️ No matching files found for {IDENT} ({SELECTED_FORMAT}).")
        return 0

    total = len(files)
    target_dir = TEMP_DIR / IDENT
    target_dir.mkdir(parents=True, exist_ok=True)
    remote_base = f"{REMOTE}:Archive/{IDENT}"

    tg.send(
        f"🚀 Starting transfer...\n"
        f"{make_bar(0)} 0%\n\n"
        f"📁 Item: {IDENT}\n"
        f"🎵 Format: {SELECTED_FORMAT}\n"
        f"📊 Files: {total}\n"
        f"☁️ Dest: {remote_base}"
    )

    ok_count = 0
    total_uploaded_bytes = 0
    failed: list[str] = []

    try:
        for idx, file_info in enumerate(files, start=1):
            filename = file_info["name"]
            try:
                local_path = safe_child_path(target_dir, filename)
            except ValueError as exc:
                logger.error("Blocked file %r: %s", filename, exc)
                failed.append(f"{filename} (unsafe path)")
                continue

            url = f"https://archive.org/download/{IDENT}/{quote(filename, safe='/')}"
            remote_dest = f"{remote_base}/{filename}"

            success = False
            last_err = ""
            for attempt in range(1, 4):
                try:
                    logger.info("[%d/%d] Downloading %s (attempt %d/3)", idx, total, filename, attempt)

                    def on_dl_progress(written: int, f_total: int) -> None:
                        tg.update(
                            render_progress(
                                stage_emoji="⬇️",
                                stage_label="Downloading" if attempt == 1 else f"Retrying ({attempt}/3)",
                                ident=IDENT,
                                fmt=SELECTED_FORMAT,
                                idx=idx,
                                total=total,
                                ok_count=ok_count,
                                filename=filename,
                                remote_base=remote_base,
                                elapsed=time.monotonic() - started_at,
                                file_done=written,
                                file_total=f_total or file_info["size"],
                                done_bytes=total_uploaded_bytes,
                            )
                        )

                    tg.update(
                        render_progress(
                            stage_emoji="⬇️",
                            stage_label="Downloading" if attempt == 1 else f"Retrying ({attempt}/3)",
                            ident=IDENT,
                            fmt=SELECTED_FORMAT,
                            idx=idx,
                            total=total,
                            ok_count=ok_count,
                            filename=filename,
                            remote_base=remote_base,
                            elapsed=time.monotonic() - started_at,
                            file_done=0,
                            file_total=file_info["size"],
                            done_bytes=total_uploaded_bytes,
                        ),
                        force=True,
                    )

                    downloaded_bytes = stream_download(url, local_path, on_progress=on_dl_progress)

                    logger.info("[%d/%d] Uploading -> %s", idx, total, remote_dest)
                    tg.update(
                        render_progress(
                            stage_emoji="☁️",
                            stage_label="Uploading to Drive",
                            ident=IDENT,
                            fmt=SELECTED_FORMAT,
                            idx=idx,
                            total=total,
                            ok_count=ok_count,
                            filename=filename,
                            remote_base=remote_base,
                            elapsed=time.monotonic() - started_at,
                            file_done=downloaded_bytes,
                            file_total=downloaded_bytes,
                            done_bytes=total_uploaded_bytes,
                        ),
                        force=True,
                    )

                    rclone_copyto(local_path, remote_dest, RCLONE_CONFIG_PATH)
                    ok_count += 1
                    total_uploaded_bytes += downloaded_bytes
                    success = True
                    break
                except Exception as exc:
                    last_err = str(exc)
                    logger.error("[%d/%d] Attempt %d failed for %s: %s", idx, total, attempt, filename, exc)
                    if attempt < 3:
                        time.sleep(5 * attempt)
                finally:
                    # Delete immediately after every file so runner disk stays clean
                    local_path.unlink(missing_ok=True)

            if not success:
                failed.append(f"{filename}: {last_err[:120]}")
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)

    pct_done = (ok_count / total) * 100.0 if total else 100.0
    elapsed_str = fmt_duration(time.monotonic() - started_at)
    header = "✅ Done!" if not failed else "⚠️ Finished with errors"
    summary = (
        f"{header} {ok_count}/{total} files uploaded\n"
        f"{make_bar(pct_done)} {pct_done:.0f}%\n\n"
        f"📁 Item: {IDENT}\n"
        f"🎵 Format: {SELECTED_FORMAT}\n"
        f"📦 Uploaded: {fmt_bytes(total_uploaded_bytes)}\n"
        f"⏱ Duration: {elapsed_str}\n"
        f"☁️ Dest: {remote_base}"
    )
    if failed:
        preview = "\n".join(f"• {item}" for item in failed[:10])
        more = f"\n...and {len(failed) - 10} more" if len(failed) > 10 else ""
        summary += f"\n\n❌ Failed ({len(failed)}):\n{preview}{more}"

    logger.info("Summary: %s", json.dumps({"ok": ok_count, "total": total, "failed": len(failed)}))
    tg.update(summary, force=True)
    notify_worker_done("done" if not failed else "failed")
    return 0 if not failed else 2


if __name__ == "__main__":
    sys.exit(main())
