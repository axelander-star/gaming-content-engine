"""Download the Piper voices. Run with ``python -m app.piper_voices fetch``.

The backend also loads missing voices on its own (``start_background``, at
start and then hourly until they are there) and the Studio can trigger a load,
so no one needs a shell on the server. The outcome of the last attempt is kept
(``last_attempt``) so the Studio can say exactly why the voice is still missing.

Fetches every voice in ``services.voice.PIPER_VOICES`` (only voices whose licence
allows commercial use) from the official repository rhasspy/piper-voices into
``PIPER_VOICE_DIR`` and checks each model against its pinned SHA256. A file that
does not match is deleted and the command fails. ``list`` shows what is there.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from core.config import Settings, get_settings
from services.voice import PIPER_VOICES

BASE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
#: Replaced in tests.
TRANSPORT: httpx.BaseTransport | None = None
#: Outcome of the last download attempt, shared by all processes via the voice folder.
STATUS_FILE = "fetch-status.json"
#: Retry a failed download in the background at most this often.
RETRY_SECONDS = 3600

log = logging.getLogger("piper_voices")
_state_lock = threading.Lock()
_running = False
#: Last attempt of this process (also when the voice folder cannot be written).
_last: dict[str, Any] = {}


class FetchError(RuntimeError):
    pass


def _download(client: httpx.Client, url: str, dest: Path) -> str:
    """Stream ``url`` to ``dest`` (via a temporary file); return the SHA256."""
    digest = hashlib.sha256()
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with client.stream("GET", url) as res:
            if res.status_code != 200:
                raise FetchError(f"{url}: HTTP {res.status_code}")
            with tmp.open("wb") as fh:
                for chunk in res.iter_bytes(1024 * 1024):
                    digest.update(chunk)
                    fh.write(chunk)
        tmp.replace(dest)
    except httpx.HTTPError as exc:
        raise FetchError(f"{url}: {type(exc).__name__}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return digest.hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(settings: Settings, names: list[str] | None = None) -> list[str]:
    """Download missing or damaged voices; returns the names that were downloaded."""
    target = Path(settings.piper_voice_dir)
    target.mkdir(parents=True, exist_ok=True)
    fetched = []
    with httpx.Client(transport=TRANSPORT, follow_redirects=True, timeout=120) as client:
        for name in names or list(PIPER_VOICES):
            if name not in PIPER_VOICES:
                raise FetchError(f"{name} ist keine freigegebene Stimme")
            folder, sha, _licence = PIPER_VOICES[name]
            model, config = target / f"{name}.onnx", target / f"{name}.onnx.json"
            if model.is_file() and config.is_file() and _sha256(model) == sha:
                continue
            got = _download(client, f"{BASE_URL}/{folder}/{name}.onnx", model)
            if got != sha:
                model.unlink(missing_ok=True)
                raise FetchError(f"{name}: Prüfsumme stimmt nicht ({got[:12]}…), Datei gelöscht")
            _download(client, f"{BASE_URL}/{folder}/{name}.onnx.json", config)
            fetched.append(name)
    return fetched


def wanted(settings: Settings) -> list[str]:
    """The voices the videos speak with (German and English)."""
    return list(dict.fromkeys([settings.piper_voice_de, settings.piper_voice_en]))


def missing(settings: Settings) -> list[str]:
    """Wanted voices whose model or config file is not in the voice folder (no checksum)."""
    target = Path(settings.piper_voice_dir)
    return [
        name
        for name in wanted(settings)
        if not (target / f"{name}.onnx").is_file() or not (target / f"{name}.onnx.json").is_file()
    ]


def _describe(exc: BaseException, settings: Settings) -> str:
    if isinstance(exc, FetchError):
        return str(exc).replace(BASE_URL + "/", "")
    if isinstance(exc, PermissionError):
        return f"keine Schreibrechte im Stimmen-Ordner {settings.piper_voice_dir}"
    if isinstance(exc, OSError) and exc.errno == 28:
        return "Festplatte voll"
    return f"{type(exc).__name__}: {exc}"[:300]


def _write_status(settings: Settings, status: dict[str, Any]) -> None:
    global _last
    _last = status
    with contextlib.suppress(OSError):
        path = Path(settings.piper_voice_dir) / STATUS_FILE
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False))
        tmp.replace(path)


def last_attempt(settings: Settings) -> dict[str, Any]:
    """The newest known attempt: ``{"at", "ok", "error", "fetched"}`` or ``{}``."""
    found = dict(_last)
    with contextlib.suppress(OSError, ValueError):
        stored = json.loads((Path(settings.piper_voice_dir) / STATUS_FILE).read_text())
        if isinstance(stored, dict) and str(stored.get("at", "")) > str(found.get("at", "")):
            found = stored
    return found


@contextlib.contextmanager
def _folder_lock(settings: Settings) -> Iterator[bool]:
    """Only one process downloads at a time (migrate job, backend)."""
    target = Path(settings.piper_voice_dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
        fh = (target / ".fetch.lock").open("a")
    except OSError:
        yield True  # cannot lock (e.g. read-only); fetch() reports the real problem
        return
    with fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def ensure(settings: Settings) -> dict[str, Any]:
    """Download the missing voices now and remember the outcome (never raises)."""
    global _running
    with _state_lock:
        if _running:
            return {"running": True}
        _running = True
    try:
        todo = missing(settings)
        if not todo:
            return {"ok": True, "fetched": []}
        with _folder_lock(settings) as mine:
            if not mine:
                return {"running": True}
            started = datetime.now(UTC).isoformat()
            try:
                fetched = fetch(settings, todo)
            except Exception as exc:  # reported in the Studio instead
                status = {"at": started, "ok": False, "error": _describe(exc, settings),
                          "fetched": []}  # fmt: skip
                log.warning("piper voices not fetched: %s", status["error"])
            else:
                status = {"at": started, "ok": True, "error": None, "fetched": fetched}
                log.info("piper voices fetched: %s", ", ".join(fetched) or "-")
            _write_status(settings, status)
            return status
    finally:
        with _state_lock:
            _running = False


def is_running() -> bool:
    return _running


def diagnose(settings: Settings) -> str | None:
    """Why the Piper voice cannot speak yet (German), ``None`` when it can."""
    if shutil.which(settings.piper_bin) is None:
        return "Piper-Programm fehlt im Server-Abbild (Paket piper-tts)"
    todo = missing(settings)
    if not todo:
        return None
    if _running:
        return "Piper-Stimmen werden gerade geladen (ca. 1 bis 3 Minuten), danach Seite neu laden"
    last = last_attempt(settings)
    if last.get("error"):
        return (
            f"Piper-Stimmen konnten nicht geladen werden ({last['error']}); Knopf „Stimmen laden“"
        )
    return f"Piper-Stimmen fehlen ({', '.join(todo)}); Knopf „Stimmen laden“"


def start_background(settings: Settings, *, keep_trying: bool = False) -> bool:
    """Load missing voices in a background thread; returns False if one is already busy.

    With ``keep_trying`` the thread tries again every ``RETRY_SECONDS`` until the
    voices are there (used once at backend start).
    """
    if _running or (not keep_trying and not missing(settings)):
        return False

    def work() -> None:
        while True:
            ensure(settings)
            if not keep_trying or not missing(settings):
                return
            time.sleep(RETRY_SECONDS)

    threading.Thread(target=work, name="piper-voices", daemon=True).start()
    return True


def autostart(settings: Settings) -> bool:
    """Called at backend start: only where voices are used (not in tests)."""
    if settings.app_env == "test" or os.environ.get("PIPER_AUTOFETCH", "1") == "0":
        return False
    if shutil.which(settings.piper_bin) is None or not missing(settings):
        return False
    return start_background(settings, keep_trying=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.piper_voices")
    parser.add_argument("command", choices=["fetch", "list"])
    args = parser.parse_args(argv)
    settings = get_settings()
    if args.command == "fetch":
        started = datetime.now(UTC).isoformat()
        try:
            done = fetch(settings)
        except Exception as exc:  # shown in the Studio as well
            error = _describe(exc, settings)
            _write_status(settings, {"at": started, "ok": False, "error": error, "fetched": []})
            print(f"Fehler: {error}")
            return 1
        _write_status(settings, {"at": started, "ok": True, "error": None, "fetched": done})
        print(f"Geladen: {', '.join(done) or 'nichts, alles vorhanden'}")
        return 0
    target = Path(settings.piper_voice_dir)
    for name, (_folder, sha, licence) in PIPER_VOICES.items():
        model = target / f"{name}.onnx"
        state = "ok" if model.is_file() and _sha256(model) == sha else "fehlt"
        print(f"{name:<26} {state:<6} {licence}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
