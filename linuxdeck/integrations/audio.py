"""PipeWire / PulseAudio controller with smart app category matching and virtual volume memory."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Category aliases so profiles work across any chat/browser/game/music app
APP_CATEGORIES: dict[str, tuple[str, ...]] = {
    "chat": ("vesktop", "discord", "webrtc", "teamspeak", "mumble", "telegram", "signal", "element"),
    "discord": ("vesktop", "discord", "webrtc"),
    "vesktop": ("vesktop", "discord", "webrtc"),
    "browser": ("chrome", "chromium", "firefox", "brave", "vivaldi", "zen", "opera", "edge", "epiphany"),
    "chrome": ("chrome", "chromium", "brave", "firefox"),
    "game": ("steam", "wine", "proton", "gamescope", "lutris", "heroic", "fmod", "sdl", "openal"),
    "steam": ("steam", "wine", "proton", "gamescope"),
    "music": ("spotify", "elisa", "rhythmbox", "amberol", "vlc", "mpv", "cider", "audacious"),
}


@dataclass
class AudioEndpoint:
    """State of a PipeWire sink, source, or application stream."""

    id: str  # pactl name or sink-input index ("" if virtual/idle app)
    kind: str  # "sink", "source", "app"
    name: str
    description: str
    volume: float  # 0.0 .. 1.0
    muted: bool = False


class PipeWireController:
    """Zero-latency cached controller for PipeWire / PulseAudio sinks, sources, and app streams."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sinks: dict[str, AudioEndpoint] = {}
        self.sources: dict[str, AudioEndpoint] = {}
        self.app_streams: dict[str, AudioEndpoint] = {}
        self.default_sink: str = ""
        self.default_source: str = ""
        self.starting_easyeffects: bool = False
        self._last_easyeffects_launch_time: float = 0.0
        # Virtual state for app targets when the app is not currently playing audio
        self._virtual_app_state: dict[str, tuple[float, bool]] = {}
        self._last_poll = 0.0
        self._last_user_action_time = 0.0
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        """Poll pactl in the background thread. Never called on the UI/button press hot path."""
        now = time.monotonic()
        if (now - self._last_user_action_time) < 0.8:
            return
        if not force and (now - self._last_poll) < 1.5:
            return
        self._last_poll = now

        try:
            info_out = subprocess.check_output(
                ["pactl", "info"], text=True, stderr=subprocess.DEVNULL, timeout=0.8
            )
            def_sink = ""
            def_source = ""
            for line in info_out.splitlines():
                if line.startswith("Default Sink:"):
                    def_sink = line.split(":", 1)[1].strip()
                elif line.startswith("Default Source:"):
                    def_source = line.split(":", 1)[1].strip()

            sinks = self._parse_pactl_blocks("sinks", "sink")
            sources = {
                k: v
                for k, v in self._parse_pactl_blocks("sources", "source").items()
                if not k.endswith(".monitor")
            }
            apps = self._parse_sink_inputs()

            with self._lock:
                if (time.monotonic() - self._last_user_action_time) >= 0.8:
                    self.default_sink = def_sink
                    self.default_source = def_source
                    self.sinks = sinks
                    self.sources = sources
                    self.app_streams = apps
                    if any("easyeffects" in k.lower() for k in sinks) or any(
                        "easyeffects" in k.lower() for k in sources
                    ):
                        self.starting_easyeffects = False
        except Exception as exc:
            logger.debug("PipeWire refresh error: %s", exc)

    def _parse_pactl_blocks(self, list_type: str, kind: str) -> dict[str, AudioEndpoint]:
        out = subprocess.check_output(
            ["pactl", "list", list_type], text=True, stderr=subprocess.DEVNULL, timeout=1.0
        )
        result: dict[str, AudioEndpoint] = {}
        current_name = ""
        current_desc = ""
        current_vol = 0.5
        current_mute = False

        for line in out.splitlines():
            s = line.strip()
            if s.startswith("Name:"):
                if current_name:
                    result[current_name] = AudioEndpoint(
                        id=current_name,
                        kind=kind,
                        name=current_name,
                        description=current_desc or current_name,
                        volume=current_vol,
                        muted=current_mute,
                    )
                current_name = s.split(":", 1)[1].strip()
                current_desc = current_name
            elif s.startswith("Description:"):
                current_desc = s.split(":", 1)[1].strip()
            elif s.startswith("Mute:"):
                current_mute = "yes" in s.lower()
            elif s.startswith("Volume:") and "balance" not in s.lower():
                m = re.search(r"(\d+)%", s)
                if m:
                    current_vol = int(m.group(1)) / 100.0

        if current_name:
            result[current_name] = AudioEndpoint(
                id=current_name,
                kind=kind,
                name=current_name,
                description=current_desc or current_name,
                volume=current_vol,
                muted=current_mute,
            )
        return result

    def _parse_sink_inputs(self) -> dict[str, AudioEndpoint]:
        out = subprocess.check_output(
            ["pactl", "list", "sink-inputs"], text=True, stderr=subprocess.DEVNULL, timeout=1.0
        )
        result: dict[str, AudioEndpoint] = {}
        cur_idx = ""
        cur_app = ""
        cur_vol = 1.0
        cur_mute = False

        for line in out.splitlines():
            s = line.strip()
            if s.startswith("Sink Input #"):
                if cur_idx and cur_app:
                    key = cur_app.lower()
                    result[key] = AudioEndpoint(
                        id=cur_idx,
                        kind="app",
                        name=cur_app,
                        description=cur_app,
                        volume=cur_vol,
                        muted=cur_mute,
                    )
                cur_idx = s.split("#", 1)[1].strip()
                cur_app = ""
                cur_vol = 1.0
                cur_mute = False
            elif s.startswith("Mute:"):
                cur_mute = "yes" in s.lower()
            elif s.startswith("Volume:") and "balance" not in s.lower():
                m = re.search(r"(\d+)%", s)
                if m:
                    cur_vol = int(m.group(1)) / 100.0
            elif s.startswith("application.name =") or s.startswith("node.name ="):
                val = s.split("=", 1)[1].strip().strip('"')
                if val and not cur_app:
                    cur_app = val
            elif s.startswith("application.process.binary ="):
                val = s.split("=", 1)[1].strip().strip('"')
                if val and not cur_app:
                    cur_app = val

        if cur_idx and cur_app:
            key = cur_app.lower()
            result[key] = AudioEndpoint(
                id=cur_idx,
                kind="app",
                name=cur_app,
                description=cur_app,
                volume=cur_vol,
                muted=cur_mute,
            )
        return result

    def resolve_target(self, target: str) -> Optional[AudioEndpoint]:
        """Instant in-memory lookup of a sink, source, or app stream."""
        t = target.strip().lower()
        with self._lock:
            if t in ("default_sink", "@default_audio_sink@", "master", "headset"):
                if self.default_sink in self.sinks:
                    return self.sinks[self.default_sink]
                # Prefer non-HDMI/non-virtual hardware headset/analog sink first
                for k, v in self.sinks.items():
                    if "hdmi" not in k.lower() and "easyeffects" not in k.lower():
                        return v
                return next(iter(self.sinks.values()), None)

            if t in ("default_source", "@default_audio_source@", "mic"):
                if self.default_source in self.sources:
                    return self.sources[self.default_source]
                for k, v in self.sources.items():
                    if "easyeffects" not in k.lower():
                        return v
                return next(iter(self.sources.values()), None)

            if t.startswith("app:"):
                app_query = t.split(":", 1)[1].strip()
                candidates = APP_CATEGORIES.get(app_query, (app_query,))
                for cand in candidates:
                    for k, v in self.app_streams.items():
                        if cand in k or cand in v.name.lower():
                            self._virtual_app_state[app_query] = (v.volume, v.muted)
                            return v
                v_vol, v_mute = self._virtual_app_state.get(app_query, (0.8, False))
                return AudioEndpoint(
                    id="",
                    kind="app",
                    name=app_query.capitalize(),
                    description=f"{app_query.capitalize()}",
                    volume=v_vol,
                    muted=v_mute,
                )

            for k, v in self.sinks.items():
                if t in k.lower() or t in v.description.lower():
                    return v
            for k, v in self.sources.items():
                if t in k.lower() or t in v.description.lower():
                    return v
            for k, v in self.app_streams.items():
                if t in k.lower() or t in v.name.lower():
                    return v

        return None

    def adjust_volume(self, target: str, delta_pct: int) -> Optional[AudioEndpoint]:
        """Optimistically update volume in memory and fire pactl asynchronously."""
        self._last_user_action_time = time.monotonic()
        ep = self.resolve_target(target)
        if ep is None:
            return None

        new_vol = max(0.0, min(1.0, ep.volume + (delta_pct / 100.0)))
        ep.volume = new_vol

        if target.strip().lower().startswith("app:"):
            app_key = target.strip().lower().split(":", 1)[1].strip()
            self._virtual_app_state[app_key] = (ep.volume, ep.muted)

        if not ep.id:
            return ep

        pct_str = f"{int(round(new_vol * 100))}%"
        cmd = (
            ["pactl", "set-sink-volume", ep.id, pct_str]
            if ep.kind == "sink"
            else ["pactl", "set-source-volume", ep.id, pct_str]
            if ep.kind == "source"
            else ["pactl", "set-sink-input-volume", ep.id, pct_str]
        )
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            logger.error("Failed to adjust volume for %s: %s", target, exc)

        return ep

    @staticmethod
    def is_easyeffects_target(target: str) -> bool:
        """Return True if a target/param or label refers to EasyEffects."""
        t = (target or "").strip().lower()
        return "easyeffects" in t or "easyfx" in t

    def is_easyeffects_running(self) -> bool:
        """Return True if EasyEffects virtual sink or source is active in PipeWire."""
        with self._lock:
            return any("easyeffects" in k.lower() for k in self.sinks) or any(
                "easyeffects" in k.lower() for k in self.sources
            )

    def is_easyeffects_process_running(self) -> bool:
        """Return True if an EasyEffects process is running or was just launched."""
        if self.is_easyeffects_running():
            return True
        if (time.monotonic() - self._last_easyeffects_launch_time) < 6.0:
            return True
        try:
            import psutil

            for proc in psutil.process_iter(["name", "cmdline"]):
                pname = (proc.info.get("name") or "").lower()
                if "easyeffects" in pname:
                    return True
                cmdline = " ".join(proc.info.get("cmdline") or ()).lower()
                if "easyeffects" in cmdline:
                    return True
        except Exception:
            pass
        return False

    def _spawn_easyeffects_process(self) -> None:
        """Spawn EasyEffects (native or Flatpak) in a detached session."""
        if shutil.which("easyeffects"):
            cmd = ["easyeffects"]
        else:
            cmd = ["flatpak", "run", "com.github.wwmm.easyeffects"]
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _wait_for_easyeffects_ready(
        self, set_default_sink_when_ready: bool = False, timeout: float = 12.0
    ) -> None:
        """Poll PipeWire briefly after launching EasyEffects so UI updates from IDLE as soon as endpoints appear."""
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                self._last_user_action_time = 0.0
                self.refresh(force=True)
                if self.is_easyeffects_running():
                    self.starting_easyeffects = False
                    if set_default_sink_when_ready:
                        self.set_default_sink("easyeffects_sink", auto_launch=False)
                    return
                time.sleep(0.25)
        finally:
            self.starting_easyeffects = False

    def launch_easyeffects(self, set_default_sink_when_ready: bool = False) -> bool:
        """Launch EasyEffects when an IDLE EasyEffects dial or button is pressed."""
        if self.is_easyeffects_running():
            return False
        self.starting_easyeffects = True
        if not self.is_easyeffects_process_running():
            self._last_easyeffects_launch_time = time.monotonic()
            try:
                self._spawn_easyeffects_process()
            except Exception as exc:
                logger.error("Failed to launch EasyEffects: %s", exc)
                self.starting_easyeffects = False
                return False
        threading.Thread(
            target=self._wait_for_easyeffects_ready,
            args=(set_default_sink_when_ready,),
            daemon=True,
        ).start()
        return True

    def toggle_mute(self, target: str, auto_launch: bool = True) -> Optional[AudioEndpoint]:
        """Optimistically toggle mute in memory and fire pactl asynchronously.
        If the target is an IDLE EasyEffects endpoint, automatically launch EasyEffects.
        """
        self._last_user_action_time = time.monotonic()
        ep = self.resolve_target(target)
        if ep is None:
            if auto_launch and self.is_easyeffects_target(target):
                self.launch_easyeffects()
            return None

        ep.muted = not ep.muted
        if target.strip().lower().startswith("app:"):
            app_key = target.strip().lower().split(":", 1)[1].strip()
            self._virtual_app_state[app_key] = (ep.volume, ep.muted)

        if not ep.id:
            return ep

        mute_arg = "1" if ep.muted else "0"
        cmd = (
            ["pactl", "set-sink-mute", ep.id, mute_arg]
            if ep.kind == "sink"
            else ["pactl", "set-source-mute", ep.id, mute_arg]
            if ep.kind == "source"
            else ["pactl", "set-sink-input-mute", ep.id, mute_arg]
        )
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            logger.error("Failed to toggle mute for %s: %s", target, exc)

        return ep

    def set_default_sink(self, query: str, auto_launch: bool = True) -> Optional[AudioEndpoint]:
        """Optimistically set the default PipeWire audio output sink.
        If the target is an IDLE EasyEffects sink, launch EasyEffects and switch once ready.
        """
        self._last_user_action_time = time.monotonic()
        ep = self.resolve_target(query)
        if ep is None:
            if auto_launch and self.is_easyeffects_target(query):
                self.launch_easyeffects(set_default_sink_when_ready=True)
            return None
        if ep.kind == "sink":
            self.default_sink = ep.id
            try:
                subprocess.Popen(
                    ["pactl", "set-default-sink", ep.id],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                logger.error("Failed to set default sink %s: %s", ep.id, exc)
        return ep
