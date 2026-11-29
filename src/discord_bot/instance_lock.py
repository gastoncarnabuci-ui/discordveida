from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import signal
from pathlib import Path
from types import FrameType
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_LOCK_PATH = "/tmp/discord_bot.lock"


class InstanceLockError(RuntimeError):
    """Raised when another bot instance with the same token is already running."""


def token_fingerprint(token: str) -> str:
    """Return a non-reversible SHA-256 fingerprint of the bot token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class InstanceLock:
    """File-based single-instance lock storing PID and hashed token."""

    def __init__(
        self,
        token: str,
        lock_path: str | Path | None = None,
    ) -> None:
        resolved = lock_path or os.getenv("BOT_LOCK_PATH") or DEFAULT_LOCK_PATH
        self.path = Path(resolved)
        self.token_hash = token_fingerprint(token)
        self.pid = os.getpid()
        self.acquired = False
        self._atexit_registered = False
        self._signals_installed = False

    def _read_existing(self) -> tuple[int, str] | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return (-1, "")

        if not isinstance(payload, dict):
            return (-1, "")
        pid = payload.get("pid")
        token_hash = payload.get("token_hash")
        if not isinstance(pid, int) or not isinstance(token_hash, str):
            return (-1, "")
        return (pid, token_hash)

    def acquire(self) -> None:
        existing = self._read_existing()
        if existing is not None:
            existing_pid, existing_hash = existing
            if (
                existing_pid != self.pid
                and is_pid_alive(existing_pid)
                and existing_hash == self.token_hash
            ):
                raise InstanceLockError(
                    f"Ya hay otra instancia del bot corriendo (PID {existing_pid}, "
                    f"lock en {self.path}). Detenela antes de iniciar otra."
                )
            if existing_pid != self.pid:
                logger.warning(
                    "Replacing orphan or stale instance lock at %s (pid=%s).",
                    self.path,
                    existing_pid,
                )

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.{self.pid}.tmp")
        payload = json.dumps({"pid": self.pid, "token_hash": self.token_hash})
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.path)
        self.acquired = True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            existing = self._read_existing()
            if existing is None:
                return
            existing_pid, existing_hash = existing
            if existing_pid == self.pid and existing_hash == self.token_hash:
                self.path.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("Could not remove instance lock %s: %s", self.path, error)
        finally:
            self.acquired = False

    def install_cleanup_handlers(self) -> None:
        if not self._atexit_registered:
            atexit.register(self.release)
            self._atexit_registered = True

        if self._signals_installed:
            return

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handler: Any = signal.getsignal(sig)

                def _handle_signal(
                    signum: int,
                    frame: FrameType | None,
                    prev: Any = previous_handler,
                ) -> None:
                    self.release()
                    if callable(prev):
                        prev(signum, frame)
                        return
                    if signum == signal.SIGINT:
                        raise KeyboardInterrupt
                    raise SystemExit(0)

                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                # Signal handlers can only be installed from the main thread.
                pass

        self._signals_installed = True
