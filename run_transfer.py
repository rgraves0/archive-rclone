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


def send_telegram(text: str) -> None:
    """Send a plain status message to Telegram (best-effort)."""
    if not BOT_TOKEN or not CHAT_ID:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": text[:4096],
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if not resp.ok:
            logger.warning("Telegram notify failed: %s %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.warning("Telegram notify error: %s", exc)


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
        files.append({"name": name, "format": fmt, "size": f.get("size") or ""})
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


def stream_download(url: str, dest: pathlib.Path, max_bytes: int = MAX_FILE_BYTES) -> None:
    with open_archive_stream(url) as resp:
        content_length = resp.headers.get("Content-Length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            raise RuntimeError(
                f"File too large ({int(content_length) / 1024**3:.2f} GB > "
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


def main() -> int:
    try:
        validate_identifier(IDENT)
        validate_remote(REMOTE)
    except ValueError as exc:
        logger.error("Invalid input: %s", exc)
        send_telegram(f"❌ Transfer aborted: {exc}")
        return 1

    if not pathlib.Path(RCLONE_CONFIG_PATH).is_file():
        msg = f"rclone config not found at {RCLONE_CONFIG_PATH}"
        logger.error(msg)
        send_telegram(f"❌ {msg}")
        return 1

    logger.info("Fetching metadata for %s (format=%s)", IDENT, SELECTED_FORMAT)
    try:
        meta = fetch_metadata(IDENT)
        files = list_files(meta, SELECTED_FORMAT)
    except Exception as exc:
        logger.exception("Metadata fetch failed")
        send_telegram(f"❌ Failed to fetch metadata for {IDENT}: {exc}")
        return 1

    if not files:
        send_telegram(f"⚠️ No matching files found for {IDENT} ({SELECTED_FORMAT}).")
        return 0

    total = len(files)
    target_dir = TEMP_DIR / IDENT
    target_dir.mkdir(parents=True, exist_ok=True)
    remote_base = f"{REMOTE}:Archive/{IDENT}"

    send_telegram(
        f"🚀 Starting transfer\n"
        f"Item: {IDENT}\n"
        f"Format: {SELECTED_FORMAT}\n"
        f"Files: {total}\n"
        f"Destination: {remote_base}"
    )

    ok_count = 0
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
                    stream_download(url, local_path)
                    logger.info("[%d/%d] Uploading -> %s", idx, total, remote_dest)
                    rclone_copyto(local_path, remote_dest, RCLONE_CONFIG_PATH)
                    ok_count += 1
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

    summary = (
        f"✅ Done! {ok_count}/{total} files uploaded\n"
        f"Item: {IDENT}\n"
        f"Format: {SELECTED_FORMAT}\n"
        f"Destination: {remote_base}"
    )
    if failed:
        preview = "\n".join(f"• {item}" for item in failed[:10])
        more = f"\n...and {len(failed) - 10} more" if len(failed) > 10 else ""
        summary += f"\n\n⚠️ Failed ({len(failed)}):\n{preview}{more}"

    logger.info("Summary:\n%s", json.dumps({"ok": ok_count, "total": total, "failed": len(failed)}))
    send_telegram(summary)
    return 0 if not failed else 2


if __name__ == "__main__":
    sys.exit(main())
