"""Official Twitch Helix API client for live stream viewer count tracking."""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_STREAMS_URL = "https://api.twitch.tv/helix/streams"


def normalize_twitch_channel(raw: str) -> str:
    """Normalize a Twitch username, @handle, or channel URL to a clean lowercase login."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text.lstrip("@").strip()
    text = re.sub(r"^https?://(?:www\.|m\.)?twitch\.tv/", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^(?:www\.|m\.)?twitch\.tv/", "", text, flags=re.IGNORECASE)
    text = text.split("?", 1)[0].split("#", 1)[0].strip("/")
    if "/" in text:
        text = text.split("/", 1)[0]
    cleaned = re.sub(r"[^a-z0-9_]", "", text.lower())
    return cleaned


def format_viewer_count(count: int) -> str:
    """Format a viewer count cleanly for compact UI displays."""
    n = max(0, int(count))
    if n < 10_000:
        return f"{n:,}"
    if n < 1_000_000:
        return f"{n / 1000.0:.1f}K".replace(".0K", "K")
    return f"{n / 1_000_000.0:.1f}M".replace(".0M", "M")


def format_viewers_subtitle(count: int) -> str:
    """Format a viewer count to fit comfortably inside a 90x90 touch tile subtitle."""
    n = max(0, int(count))
    if n == 1:
        return "1 VIEWER"
    if n < 1000:
        return f"{n} VIEWERS"
    return f"{format_viewer_count(n)} VW"


@dataclass
class TwitchViewerState:
    """Snapshot of live Twitch stream status and viewer telemetry."""

    channel: str = ""
    configured: bool = False
    live: bool = False
    viewer_count: int = 0
    peak_viewers: int = 0
    stream_title: str = ""
    game_name: str = ""
    last_updated_mono: float = 0.0
    last_error: str = ""
    viewer_history: list[float] = field(default_factory=list)


class _AuthError(Exception):
    """Raised internally when Twitch rejects OAuth or Helix credentials."""


class _RateLimitError(Exception):
    """Raised internally when Twitch returns HTTP 429."""


class TwitchViewerTracker:
    """Thread-safe Twitch Helix stream viewer tracker using App Access Tokens."""

    def __init__(
        self,
        channel: str = "",
        client_id: str = "",
        client_secret: str = "",
        is_streaming_fn: Optional[Callable[[], bool]] = None,
        http_opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        self._cfg_channel = normalize_twitch_channel(channel)
        self._cfg_client_id = str(client_id or "").strip()
        self._cfg_client_secret = str(client_secret or "").strip()
        self._auto_channel = ""

        self._is_streaming_fn = is_streaming_fn
        self._http_opener = http_opener or urllib.request.urlopen

        self._access_token = ""
        self._token_expires_at = 0.0
        self._history: collections.deque[float] = collections.deque(maxlen=18)

        self._state = TwitchViewerState()
        self._sync_state_config_locked()

        self.on_state_changed: Optional[Callable[[TwitchViewerState], None]] = None

    @property
    def effective_channel(self) -> str:
        with self._lock:
            return self._resolve_channel_locked()

    @property
    def effective_client_id(self) -> str:
        with self._lock:
            return self._resolve_client_id_locked()

    @property
    def effective_client_secret(self) -> str:
        with self._lock:
            return self._resolve_client_secret_locked()

    @property
    def state(self) -> TwitchViewerState:
        with self._lock:
            return replace(self._state, viewer_history=list(self._state.viewer_history))

    def _resolve_channel_locked(self) -> str:
        if self._cfg_channel:
            return self._cfg_channel
        env_ch = os.environ.get("LINUXDECK_TWITCH_CHANNEL") or os.environ.get("TWITCH_CHANNEL") or ""
        norm_env = normalize_twitch_channel(env_ch)
        if norm_env:
            return norm_env
        return self._auto_channel

    def _resolve_client_id_locked(self) -> str:
        if self._cfg_client_id:
            return self._cfg_client_id
        return (
            os.environ.get("LINUXDECK_TWITCH_CLIENT_ID")
            or os.environ.get("TWITCH_CLIENT_ID")
            or ""
        ).strip()

    def _resolve_client_secret_locked(self) -> str:
        if self._cfg_client_secret:
            return self._cfg_client_secret
        return (
            os.environ.get("LINUXDECK_TWITCH_CLIENT_SECRET")
            or os.environ.get("TWITCH_CLIENT_SECRET")
            or ""
        ).strip()

    def _sync_state_config_locked(self) -> bool:
        prev_ch = self._state.channel
        prev_cfg = self._state.configured
        ch = self._resolve_channel_locked()
        cid = self._resolve_client_id_locked()
        csec = self._resolve_client_secret_locked()
        configured = bool(ch and cid and csec)
        self._state.channel = ch
        self._state.configured = configured
        if not configured:
            self._state.live = False
            self._state.viewer_count = 0
            self._state.peak_viewers = 0
            self._state.stream_title = ""
            self._state.game_name = ""
            self._state.last_error = ""
            self._history.clear()
            self._state.viewer_history = []
        return (prev_ch != ch) or (prev_cfg != configured)

    def configure(self, channel: str = "", client_id: str = "", client_secret: str = "") -> None:
        """Update Twitch credentials/channel and wake the background poller."""
        norm_ch = normalize_twitch_channel(channel)
        clean_id = str(client_id or "").strip()
        clean_sec = str(client_secret or "").strip()
        with self._lock:
            creds_changed = (clean_id != self._cfg_client_id) or (clean_sec != self._cfg_client_secret)
            ch_changed = norm_ch != self._cfg_channel
            self._cfg_channel = norm_ch
            self._cfg_client_id = clean_id
            self._cfg_client_secret = clean_sec
            if creds_changed:
                self._access_token = ""
                self._token_expires_at = 0.0
            if ch_changed:
                self._state.live = False
                self._state.viewer_count = 0
                self._state.peak_viewers = 0
                self._state.stream_title = ""
                self._state.game_name = ""
                self._state.last_updated_mono = 0.0
                self._history.clear()
                self._state.viewer_history = []
            self._state.last_error = ""
            self._sync_state_config_locked()
        self._wake.set()

    def set_auto_channel(self, channel: str) -> None:
        """Set auto-discovered channel (e.g. from StarStream) used when no explicit channel is configured."""
        norm = normalize_twitch_channel(channel)
        changed = False
        with self._lock:
            if norm == self._auto_channel:
                return
            self._auto_channel = norm
            changed = self._sync_state_config_locked()
            if changed:
                self._state.live = False
                self._state.viewer_count = 0
                self._state.peak_viewers = 0
                self._state.stream_title = ""
                self._state.game_name = ""
                self._state.last_updated_mono = 0.0
                self._state.last_error = ""
                self._history.clear()
                self._state.viewer_history = []
        if changed:
            self._wake.set()

    def start(self) -> None:
        """Start the background Twitch Helix polling thread."""
        if self._running:
            return
        self._running = True
        self._wake.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="LinuxDeckTwitch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the background Twitch Helix polling thread cleanly."""
        self._running = False
        self._wake.set()
        if self._thread and self._thread.is_alive():
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=1.0)
        self._thread = None

    def request_refresh(self, force: bool = False) -> None:
        """Wake the poller immediately to refresh viewer status."""
        if force:
            with self._lock:
                self._state.last_error = ""
        self._wake.set()

    def _fetch_app_access_token(self, client_id: str, client_secret: str, timeout: float = 4.0) -> str:
        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            TWITCH_TOKEN_URL,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._http_opener(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code in (400, 401, 403):
                raise _AuthError("Twitch OAuth rejected credentials") from None
            if code == 429:
                raise _RateLimitError("Twitch OAuth rate limited") from None
            raise

        token = str(payload.get("access_token") or "").strip()
        if not token:
            raise _AuthError("Twitch OAuth returned empty access token")
        expires_in = float(payload.get("expires_in", 3600) or 3600)
        with self._lock:
            if client_id == self._resolve_client_id_locked() and client_secret == self._resolve_client_secret_locked():
                self._access_token = token
                self._token_expires_at = time.monotonic() + max(60.0, expires_in - 120.0)
        return token

    def _fetch_streams(self, channel: str, client_id: str, token: str, timeout: float = 4.0) -> dict[str, Any]:
        qs = urllib.parse.urlencode({"user_login": channel})
        req = urllib.request.Request(
            f"{TWITCH_STREAMS_URL}?{qs}",
            headers={
                "Client-Id": client_id,
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with self._http_opener(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    exc.close()
                except Exception:
                    pass
                raise _RateLimitError("Twitch Helix rate limited") from None
            raise

    def poll_once(self, timeout: float = 4.0) -> TwitchViewerState:
        """Perform a single synchronous poll against Twitch Helix and update state."""
        with self._lock:
            self._sync_state_config_locked()
            channel = self._resolve_channel_locked()
            client_id = self._resolve_client_id_locked()
            client_secret = self._resolve_client_secret_locked()
            if not (channel and client_id and client_secret):
                return replace(self._state, viewer_history=list(self._state.viewer_history))
            token = self._access_token if (self._access_token and time.monotonic() < self._token_expires_at) else ""

        payload: Optional[dict[str, Any]] = None
        err_code = ""
        try:
            if not token:
                token = self._fetch_app_access_token(client_id, client_secret, timeout=timeout)
            try:
                payload = self._fetch_streams(channel, client_id, token, timeout=timeout)
            except urllib.error.HTTPError as exc:
                code = exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                if code == 401:
                    with self._lock:
                        self._access_token = ""
                        self._token_expires_at = 0.0
                    token = self._fetch_app_access_token(client_id, client_secret, timeout=timeout)
                    try:
                        payload = self._fetch_streams(channel, client_id, token, timeout=timeout)
                    except urllib.error.HTTPError as retry_exc:
                        rc = retry_exc.code
                        try:
                            retry_exc.close()
                        except Exception:
                            pass
                        if rc in (400, 401, 403):
                            raise _AuthError("Twitch Helix authentication failed") from None
                        if rc == 429:
                            raise _RateLimitError("Twitch Helix rate limited") from None
                        raise
                elif code == 403:
                    raise _AuthError("Twitch Helix forbidden") from None
                else:
                    raise
        except _AuthError:
            err_code = "AUTH ERR"
        except _RateLimitError:
            err_code = "RATE LIM"
        except Exception as exc:
            logger.debug("Twitch Helix poll failed: %s", exc)
            err_code = "NET ERR"

        callback_snapshot: Optional[TwitchViewerState] = None
        with self._lock:
            if (
                channel != self._resolve_channel_locked()
                or client_id != self._resolve_client_id_locked()
                or client_secret != self._resolve_client_secret_locked()
            ):
                return replace(self._state, viewer_history=list(self._state.viewer_history))

            prev_key = (
                self._state.configured,
                self._state.channel,
                self._state.live,
                self._state.viewer_count,
                self._state.last_error,
                self._state.stream_title,
                self._state.game_name,
            )
            first_poll = self._state.last_updated_mono == 0.0
            self._state.channel = channel
            self._state.configured = True
            self._state.last_updated_mono = time.monotonic()

            if err_code:
                self._state.last_error = err_code
                if err_code == "AUTH ERR":
                    self._state.live = False
                    self._state.viewer_count = 0
            elif payload is not None:
                data = payload.get("data") or []
                live_entry = None
                for entry in data:
                    if isinstance(entry, dict) and str(entry.get("type") or "live").lower() == "live":
                        live_entry = entry
                        break
                self._state.last_error = ""
                if live_entry is not None:
                    vc = max(0, int(live_entry.get("viewer_count", 0) or 0))
                    if not self._state.live:
                        self._history.clear()
                        self._state.peak_viewers = vc
                    else:
                        self._state.peak_viewers = max(self._state.peak_viewers, vc)
                    self._history.append(float(vc))
                    self._state.live = True
                    self._state.viewer_count = vc
                    self._state.stream_title = str(live_entry.get("title") or "")
                    self._state.game_name = str(live_entry.get("game_name") or "")
                    self._state.viewer_history = list(self._history)
                else:
                    self._state.live = False
                    self._state.viewer_count = 0
                    self._state.peak_viewers = 0
                    self._state.stream_title = ""
                    self._state.game_name = ""
                    self._history.clear()
                    self._state.viewer_history = []

            new_key = (
                self._state.configured,
                self._state.channel,
                self._state.live,
                self._state.viewer_count,
                self._state.last_error,
                self._state.stream_title,
                self._state.game_name,
            )
            snapshot = replace(self._state, viewer_history=list(self._state.viewer_history))
            if first_poll or new_key != prev_key:
                callback_snapshot = snapshot

        if callback_snapshot is not None and self.on_state_changed:
            try:
                self.on_state_changed(callback_snapshot)
            except Exception:
                pass
        return snapshot

    def _poll_loop(self) -> None:
        while self._running:
            st = self.state
            if st.configured:
                st = self.poll_once()

            if not self._running:
                break

            streaming_hint = False
            if self._is_streaming_fn:
                try:
                    streaming_hint = bool(self._is_streaming_fn())
                except Exception:
                    streaming_hint = False

            if st.last_error == "AUTH ERR":
                interval = 60.0
            elif st.live or streaming_hint:
                interval = 15.0
            else:
                interval = 30.0

            self._wake.wait(interval)
            self._wake.clear()
