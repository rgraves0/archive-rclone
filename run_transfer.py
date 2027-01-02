import html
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
GITHUB_RUN_ID = os.environ.get("GITHUB_RUN_ID", "").strip()

PROGRESS_INTERVAL = 2.5  # seconds between Telegram edits (avoids 429 flood)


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
            return f"{size:.2f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024
    return f"{size:.2f}TB"


def fmt_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m}m{s}s"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def make_bar(pct: float, width: int = 12) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "[" + "■" * filled + "□" * (width - filled) + "]"


def short_name(name: str, limit: int = 44) -> str:
    base = name.split("/")[-1] if "/" in name else name
    return base if len(base) <= limit else base[: limit - 3] + "..."


def esc(val: str) -> str:
    return html.escape(str(val), quote=False)


def get_rclone_version() -> str:
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        return "rclone"
    try:
        out = subprocess.check_output([rclone_bin, "version"], text=True, timeout=5)
        first = out.splitlines()[0].strip()
        return first
    except Exception:
        return "rclone"


def get_rclone_link(remote_path: str, config_path: str) -> str | None:
    """Fetch shareable Google Drive folder link via `rclone link`."""
    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        return None
    try:
        result = subprocess.run(
            [rclone_bin, "link", remote_path, "--config", config_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            shell=False,
        )
        if result.returncode == 0:
            link = result.stdout.strip().splitlines()[-1].strip()
            if link.startswith("http://") or link.startswith("https://"):
                return link
        logger.warning("rclone link failed: %s", (result.stderr or result.stdout).strip())
    except Exception as exc:
        logger.warning("rclone link error: %s", exc)
    return None


def get_runner_stats(target_dir: pathlib.Path) -> tuple[str, str, str]:
    """Read RAM %, FREE disk, and CPU load without external packages."""
    ram_pct = "n/a"
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        if total > 0:
            ram_pct = f"{((total - avail) / total) * 100:.1f}%"
    except Exception:
        pass

    free_disk = "n/a"
    try:
        du = shutil.disk_usage(target_dir if target_dir.exists() else "/")
        pct = (du.free / du.total) * 100 if du.total else 0
        free_disk = f"{fmt_bytes(du.free)} [{pct:.1f}%]"
    except Exception:
        pass

    load_str = "n/a"
    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        load_str = f"{min(100.0, (load1 / cpus) * 100):.1f}%"
    except Exception:
        pass

    return load_str, free_disk, ram_pct


class TelegramProgress:
    """Single editable MLTB-style HTML status message with rate-limited updates."""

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

    def send(
        self,
        html_text: str,
        with_cancel: bool = False,
        reply_markup: dict | None = None,
    ) -> None:
        payload: dict = {
            "chat_id": self.chat_id,
            "text": html_text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        data = self._post("sendMessage", payload)
        if data and data.get("ok"):
            self.message_id = data["result"]["message_id"]
            self._last_edit = time.monotonic()
            self._last_text = html_text[:4096]

    def update(
        self,
        html_text: str,
        force: bool = False,
        with_cancel: bool = True,
        reply_markup: dict | None = None,
    ) -> None:
        clean = html_text[:4096]
        if not self.message_id:
            self.send(clean, with_cancel=with_cancel, reply_markup=reply_markup)
            return
        if clean == self._last_text and reply_markup is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_edit) < PROGRESS_INTERVAL:
            return
        payload: dict = {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "text": clean,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._post("editMessageText", payload)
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
        start_ts = time.monotonic()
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
                    dt = max(0.001, time.monotonic() - start_ts)
                    speed = written / dt
                    on_progress(written, total_bytes, speed, dt)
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


def render_mltb_status(
    idx: int,
    total: int,
    ok_count: int,
    filename: str,
    status_label: str,
    engine_str: str,
    remote_base: str,
    uptime: float,
    target_dir: pathlib.Path,
    file_done: int = 0,
    file_total: int = 0,
    speed: float = 0.0,
    file_elapsed: float = 0.0,
    done_bytes: int = 0,
) -> str:
    if file_total > 0:
        file_pct = min(100.0, (file_done / file_total) * 100.0)
        processed = f"<i>{fmt_bytes(file_done)} of {fmt_bytes(file_total)}</i>"
    elif file_done > 0:
        file_pct = 0.0
        processed = f"<i>{fmt_bytes(file_done)}</i>"
    else:
        file_pct = 0.0
        processed = "<i>Preparing...</i>"

    if speed > 0 and file_total > file_done:
        eta = (file_total - file_done) / speed
        time_line = f"<i>{fmt_duration(file_elapsed)} of {fmt_duration(file_elapsed + eta)} (ETA: {fmt_duration(eta)})</i>"
    else:
        time_line = f"<i>{fmt_duration(file_elapsed)}</i>"

    speed_str = f"<i>{fmt_bytes(speed)}/s</i>" if speed > 0 else "<i>--</i>"
    cpu_str, free_str, ram_str = get_runner_stats(target_dir)

    return (
        f"<b>{idx}.</b> <i>{esc(short_name(filename))}</i>\n\n"
        f"<b>Item</b> → <code>{esc(IDENT)}</code> ({idx}/{total})\n"
        f"├ <code>{make_bar(file_pct)}</code> <i>{file_pct:.2f}%</i>\n"
        f"├ <b>Processed</b> → {processed}\n"
        f"├ <b>Status</b> → <b>{esc(status_label)}</b>\n"
        f"├ <b>Speed</b> → {speed_str}\n"
        f"├ <b>Time</b> → {time_line}\n"
        f"├ <b>Engine</b> → <i>{esc(engine_str)}</i>\n"
        f"├ <b>In Mode</b> → <i>#archive ({esc(SELECTED_FORMAT)})</i>\n"
        f"├ <b>Out Mode</b> → <i>#rclone</i>\n"
        f"├ <b>Dest</b> → <code>{esc(remote_base)}</code>\n"
        f"├ <b>Uploaded</b> → <i>{ok_count}/{total} ({fmt_bytes(done_bytes)})</i>\n"
        f"└ <b>Stop</b> → /c_{esc(GITHUB_RUN_ID) if GITHUB_RUN_ID else 'latest'}\n\n"
        f"<b>Bot Stats</b>\n"
        f"├ <b>CPU</b> → <i>{cpu_str}</i> | <b>F</b> → <i>{free_str}</i>\n"
        f"└ <b>RAM</b> → <i>{ram_str}</i> | <b>UP</b> → <i>{fmt_duration(uptime)}</i>"
    )


def main() -> int:
    tg = TelegramProgress(BOT_TOKEN, CHAT_ID)
    started_at = time.monotonic()

    try:
        validate_identifier(IDENT)
        validate_remote(REMOTE)
    except ValueError as exc:
        logger.error("Invalid input: %s", exc)
        tg.send(f"<b>Transfer aborted:</b> <code>{esc(str(exc))}</code>")
        return 1

    if not pathlib.Path(RCLONE_CONFIG_PATH).is_file():
        msg = f"rclone config not found at {RCLONE_CONFIG_PATH}"
        logger.error(msg)
        tg.send(f"<b>Error:</b> <code>{esc(msg)}</code>")
        return 1

    engine_str = get_rclone_version()
    logger.info("Fetching metadata for %s (format=%s)", IDENT, SELECTED_FORMAT)
    try:
        meta = fetch_metadata(IDENT)
        files = list_files(meta, SELECTED_FORMAT)
    except Exception as exc:
        logger.exception("Metadata fetch failed")
        tg.send(f"<b>Metadata Error:</b> <code>{esc(str(exc))}</code>")
        return 1

    if not files:
        tg.send(f"No matching files found for <code>{esc(IDENT)}</code> ({esc(SELECTED_FORMAT)}).")
        return 0

    total = len(files)
    target_dir = TEMP_DIR / IDENT
    target_dir.mkdir(parents=True, exist_ok=True)
    remote_base = f"{REMOTE}:Archive/{IDENT}"

    tg.send(
        f"<b>Starting Transfer...</b>\n"
        f"├ <b>Item</b> → <code>{esc(IDENT)}</code>\n"
        f"├ <b>Format</b> → <i>{esc(SELECTED_FORMAT)}</i>\n"
        f"├ <b>Files</b> → <i>{total}</i>\n"
        f"└ <b>Dest</b> → <code>{esc(remote_base)}</code>",
        with_cancel=True,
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
                    status_lbl = "Download" if attempt == 1 else f"Retry ({attempt}/3)"

                    def on_dl_progress(written: int, f_total: int, speed: float, dt: float) -> None:
                        tg.update(
                            render_mltb_status(
                                idx=idx,
                                total=total,
                                ok_count=ok_count,
                                filename=filename,
                                status_label=status_lbl,
                                engine_str=engine_str,
                                remote_base=remote_base,
                                uptime=time.monotonic() - started_at,
                                target_dir=target_dir,
                                file_done=written,
                                file_total=f_total or file_info["size"],
                                speed=speed,
                                file_elapsed=dt,
                                done_bytes=total_uploaded_bytes,
                            ),
                            with_cancel=True,
                        )

                    tg.update(
                        render_mltb_status(
                            idx=idx,
                            total=total,
                            ok_count=ok_count,
                            filename=filename,
                            status_label=status_lbl,
                            engine_str=engine_str,
                            remote_base=remote_base,
                            uptime=time.monotonic() - started_at,
                            target_dir=target_dir,
                            file_done=0,
                            file_total=file_info["size"],
                            done_bytes=total_uploaded_bytes,
                        ),
                        force=True,
                        with_cancel=True,
                    )

                    downloaded_bytes = stream_download(url, local_path, on_progress=on_dl_progress)

                    logger.info("[%d/%d] Uploading -> %s", idx, total, remote_dest)
                    tg.update(
                        render_mltb_status(
                            idx=idx,
                            total=total,
                            ok_count=ok_count,
                            filename=filename,
                            status_label="Upload",
                            engine_str=engine_str,
                            remote_base=remote_base,
                            uptime=time.monotonic() - started_at,
                            target_dir=target_dir,
                            file_done=downloaded_bytes,
                            file_total=downloaded_bytes,
                            done_bytes=total_uploaded_bytes,
                        ),
                        force=True,
                        with_cancel=True,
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

    elapsed_str = fmt_duration(time.monotonic() - started_at)
    drive_link = get_rclone_link(remote_base, RCLONE_CONFIG_PATH) if ok_count > 0 else None

    subfolders = len({pathlib.PurePosixPath(f["name"]).parent.as_posix() for f in files if "/" in f["name"]})
    fmt_tag = re.sub(r"[^A-Za-z0-9_]", "", SELECTED_FORMAT) or "ALL"

    action_note = (
        f"Uploaded {ok_count}/{total} files to Google Drive"
        if not failed
        else f"Finished with errors ({ok_count}/{total} uploaded)"
    )

    summary_lines = [
        f"<i>{esc(IDENT)}</i>",
        "┃",
        f"┠ <b>Task Size</b> → {fmt_bytes(total_uploaded_bytes)}",
        f"┠ <b>Time Taken</b> → {elapsed_str}",
        f"┠ <b>In Mode</b> → #Archive (#{esc(fmt_tag)})",
        f"┠ <b>Out Mode</b> → #RClone",
        f"┠ <b>Engine</b> → <i>{esc(engine_str)}</i>",
        "┃",
        "┠ <b>Type</b> → Folder",
        f"┠ <b>SubFolders</b> → {subfolders}",
        f"┠ <b>Files</b> → {ok_count}/{total}",
        "┃",
        "┖ <b>Task By</b> → @rgraves",
        "",
        "〒 <b><u>Action Performed :</u></b>",
        f"<blockquote>{esc(action_note)}</blockquote>",
    ]
    summary = "\n".join(summary_lines)

    if failed:
        preview = "\n".join(f"• <code>{esc(item)}</code>" for item in failed[:10])
        more = f"\n...and {len(failed) - 10} more" if len(failed) > 10 else ""
        summary += f"\n\n<b>Failed ({len(failed)}):</b>\n{preview}{more}"

    reply_markup = None
    if drive_link:
        reply_markup = {
            "inline_keyboard": [
                [{"text": "☁️ Cloud Link", "url": drive_link}]
            ]
        }

    logger.info("Summary: %s", json.dumps({"ok": ok_count, "total": total, "failed": len(failed), "link": drive_link}))
    tg.update(summary, force=True, with_cancel=False, reply_markup=reply_markup)
    notify_worker_done("done" if not failed else "failed")
    return 0 if not failed else 2


if __name__ == "__main__":
    sys.exit(main())
