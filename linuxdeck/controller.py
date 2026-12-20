"""Main controller daemon orchestrating hardware events, coalesced dirty-tile rendering, and Linux integrations."""

from __future__ import annotations

import datetime
import json
import logging
import math
import threading
import time
import urllib.request
from typing import Callable, Optional

from PIL import Image

from .config import (
    ButtonConfig,
    DialConfig,
    KeyConfig,
    ProfileConfig,
    create_default_profile,
    create_sc_pilot_page,
    create_sc_ship_vitals_page,
    load_profile,
    save_profile,
)
from .driver import HAPTIC_LONG, HAPTIC_MEDIUM, HAPTIC_SHORT, LoupedeckDriver, TouchEvent
from .integrations.audio import PipeWireController
from .integrations.obs import OBSController
from .integrations.sc_telemetry import (
    SC_DIAL_MODES,
    SC_STATE_TOGGLES,
    SCTelemetryClient,
    SCTelemetrySnapshot,
    eval_sc_annunciator,
    eval_sc_gauge,
    eval_sc_toggle,
)
from .integrations.system_actions import MediaAndSystemActions, format_keybind_badge
from .integrations.telemetry import TelemetryCollector
from .integrations.twitch import (
    TwitchViewerState,
    TwitchViewerTracker,
    format_viewers_subtitle,
)
from .renderer import (
    blend_rgb,
    hex_to_rgb,
    is_strip_text_overflowing,
    is_tile_text_overflowing,
    render_key_tile,
    render_strip_slot,
)

logger = logging.getLogger(__name__)

# Distinct multi-pulse haptic patterns for Star Citizen notifications: list of (waveform, delay_after_sec)
SC_HAPTIC_PROMPT_ARRIVAL: list[tuple[int, float]] = [
    (HAPTIC_LONG, 0.16),
    (HAPTIC_MEDIUM, 0.14),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_PROMPT_REMINDER: list[tuple[int, float]] = [
    (HAPTIC_MEDIUM, 0.14),
    (HAPTIC_SHORT, 0.0),
]
SC_HAPTIC_INCAP_REMINDER: list[tuple[int, float]] = [
    (HAPTIC_SHORT, 0.14),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_DEATH: list[tuple[int, float]] = [
    (HAPTIC_LONG, 0.22),
    (HAPTIC_LONG, 0.22),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_DANGER: list[tuple[int, float]] = [
    (HAPTIC_LONG, 0.16),
    (HAPTIC_SHORT, 0.12),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_CRIMESTAT: list[tuple[int, float]] = [
    (HAPTIC_LONG, 0.18),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_COMPLETE: list[tuple[int, float]] = [
    (HAPTIC_SHORT, 0.11),
    (HAPTIC_MEDIUM, 0.13),
    (HAPTIC_LONG, 0.0),
]
SC_HAPTIC_FAILED: list[tuple[int, float]] = [
    (HAPTIC_LONG, 0.18),
    (HAPTIC_MEDIUM, 0.0),
]
SC_HAPTIC_INFO: list[tuple[int, float]] = [
    (HAPTIC_MEDIUM, 0.12),
    (HAPTIC_MEDIUM, 0.0),
]
SC_HAPTIC_AUEC: list[tuple[int, float]] = [
    (HAPTIC_SHORT, 0.10),
    (HAPTIC_MEDIUM, 0.12),
    (HAPTIC_SHORT, 0.0),
]

SC_NOTIFICATION_PATTERNS: dict[str, list[tuple[int, float]]] = {
    "prompt_shown": SC_HAPTIC_PROMPT_ARRIVAL,
    "player_death": SC_HAPTIC_DEATH,
    "player_injury": SC_HAPTIC_DANGER,
    "medical_beacon": SC_HAPTIC_DANGER,
    "signal_lost": SC_HAPTIC_DANGER,
    "crimestat_alert": SC_HAPTIC_CRIMESTAT,
    "contract_complete": SC_HAPTIC_COMPLETE,
    "blueprint_received": SC_HAPTIC_COMPLETE,
    "contract_failed": SC_HAPTIC_FAILED,
    "contract_abandoned": SC_HAPTIC_FAILED,
    "contract_accepted": SC_HAPTIC_INFO,
    "party_qt": SC_HAPTIC_INFO,
    "auec_awarded": SC_HAPTIC_AUEC,
    "auec_transfer": SC_HAPTIC_AUEC,
    "commodity_sold": SC_HAPTIC_AUEC,
}


class StreamControllerEngine:
    """Ultra-low-latency state machine and daemon loop for LinuxDeck."""

    def __init__(self, profile: Optional[ProfileConfig] = None, force_autoconfig: bool = False) -> None:
        self.profile = profile or load_profile(force_autoconfig=force_autoconfig)
        self.driver = LoupedeckDriver()
        self.audio = PipeWireController()
        self.obs = OBSController()
        self.telemetry = TelemetryCollector()
        self.media = MediaAndSystemActions()
        self._prev_obs_streaming = False
        self._prev_twitch_live: Optional[bool] = None
        self._prev_twitch_error: str = ""
        self.twitch = TwitchViewerTracker(
            channel=self.profile.twitch_channel,
            client_id=self.profile.twitch_client_id,
            client_secret=self.profile.twitch_client_secret,
            is_streaming_fn=lambda: self.obs.streaming,
        )
        self.twitch.on_state_changed = self._on_twitch_state_changed

        # Star Citizen 5.0 native gRPC Telemetry API client
        self._prev_sc5_conn_state: str = ""
        self._sc_dial_tabs: dict[int, int] = {}
        self.sc_telemetry = SCTelemetryClient(
            enabled=self.profile.sc_telemetry_enabled,
            host=self.profile.sc_telemetry_host,
            port=self.profile.sc_telemetry_port,
            passphrase=self.profile.sc_telemetry_passphrase,
        )
        self.sc_telemetry.on_state_changed = self._on_sc5_state_changed
        self.sc_telemetry.on_game_event = self._on_sc5_game_event
        self.sc_telemetry.on_context_changed = self._on_sc5_context_changed

        self.obs.ensure_websocket_enabled_in_config()

        self.current_page_index = 0
        self.screen_sleeping = False
        self._pressed_keys: set[int] = set()
        self._obs_stream_confirm_armed_at: float = 0.0
        self._obs_stream_confirm_timeout: float = 3.5

        # Circle (Button 0) tap-or-hold modifier state for second shortcut bank
        self._btn0_held: bool = False
        self._btn0_pressed_at: float = 0.0
        self._btn0_used_as_modifier: bool = False
        self._btn0_tap_max_sec: float = 0.45
        self._btn0_overlay_delay_sec: float = 0.14

        # Star Citizen / StarStream live event effects state
        self._sc_last_event_seq: int = -1
        self._sc_death_alert_until: float = 0.0
        self._sc_death_title: str = "K.I.A. // FLATLINE"
        self._sc_death_subtitle: str = "SIGNAL LOST"
        self._sc_death_vehicle: str = ""
        self._sc_incapacitated: bool = False
        self._sc_incap_since_wall: float = 0.0
        self._sc_incap_started_mono: float = 0.0
        self._sc_incap_beacon: bool = False
        self._sc_incap_beacon_sending_until: float = 0.0
        self._sc_incap_regen_confirm_armed_at: float = 0.0
        self._sc_incap_regen_confirm_timeout: float = 3.5
        self._sc_incap_regenerating_until: float = 0.0
        self._sc_incap_dismissed_since_wall: float = 0.0
        self._sc_incap_last_reminder: float = 0.0
        self._sc_incap_reminder_interval: float = 8.0
        self._sc_active_prompt: Optional[dict] = None
        self._sc_pre_prompt_page: Optional[int] = None
        self._sc_prompt_last_reminder: float = 0.0
        self._sc_prompt_reminder_interval: float = 3.0
        self._haptic_seq_id: int = 0
        self._sc_last_anim_render: float = 0.0
        self._sc_had_death_alert: bool = False
        self._sc_poll_thread: Optional[threading.Thread] = None
        self.sc_state: dict = {}
        self._has_overflowing_text: bool = False

        # Cached rendered images for GUI preview and dirty-tile diffing
        self.last_screen_image: Image.Image = Image.new("RGB", (480, 270), (8, 10, 14))
        self.last_key_images: list[Image.Image] = [
            Image.new("RGB", (90, 90), (8, 10, 14)) for _ in range(12)
        ]
        self.last_strip_images: list[Image.Image] = [
            Image.new("RGB", (60, 90), (8, 10, 14)) for _ in range(6)
        ]
        self.last_button_leds: list[tuple[int, int, int]] = [(0, 255, 100)] * 8

        # Sent hardware state for dirty-tile & dirty-LED diffing
        self._sent_key_bytes: list[bytes] = [b""] * 12
        self._sent_strip_bytes: list[bytes] = [b""] * 6
        self._sent_button_leds: list[Optional[tuple[int, int, int]]] = [None] * 8

        self._running = False
        self._loop_thread: Optional[threading.Thread] = None
        self._render_thread: Optional[threading.Thread] = None
        self._render_lock = threading.Lock()
        self._render_event = threading.Event()
        self._force_full_render = False

        # GUI / listener callbacks
        self.on_screen_updated: Optional[Callable[[Image.Image], None]] = None
        self.on_event_log: Optional[Callable[[str], None]] = None
        self.on_page_changed: Optional[Callable[[int], None]] = None
        self.on_status_changed: Optional[Callable[[bool, str, str], None]] = None

        # Wire hardware callbacks
        self.driver.on_button = self._on_hw_button
        self.driver.on_dial_press = self._on_hw_dial_press
        self.driver.on_dial_rotate = self._on_hw_dial_rotate
        self.driver.on_touch = self._on_hw_touch
        self.driver.on_swipe = self._on_hw_swipe
        self.driver.on_connection_changed = self._on_hw_connection_changed

    def log_event(self, message: str) -> None:
        logger.info(message)
        if self.on_event_log:
            try:
                self.on_event_log(message)
            except Exception:
                pass

    def play_haptic_pattern(self, pulses: list[tuple[int, float]]) -> None:
        """Play a single or multi-pulse haptic sequence without blocking the caller."""
        if not pulses or not self.profile.haptics_enabled or not self.driver.connected:
            return
        self._haptic_seq_id += 1
        seq_id = self._haptic_seq_id
        first_wave, first_delay = pulses[0]
        self.driver.vibrate(first_wave)
        remaining = list(pulses[1:])
        if not remaining:
            return

        def _run_pulses() -> None:
            delay = first_delay
            for wave, next_delay in remaining:
                if delay > 0:
                    time.sleep(delay)
                if (
                    not self.driver.connected
                    or not self.profile.haptics_enabled
                    or self._haptic_seq_id != seq_id
                ):
                    return
                self.driver.vibrate(wave)
                delay = next_delay

        threading.Thread(target=_run_pulses, name="LinuxDeckHaptic", daemon=True).start()

    def auto_configure_for_system(self) -> ProfileConfig:
        """Re-run hardware and software auto-discovery for this PC and apply the generated profile."""
        prev_tw_ch = self.profile.twitch_channel
        prev_tw_id = self.profile.twitch_client_id
        prev_tw_sec = self.profile.twitch_client_secret
        prev_tw_show = self.profile.show_viewers_on_active_scene
        prev_sc_en = self.profile.sc_telemetry_enabled
        prev_sc_host = self.profile.sc_telemetry_host
        prev_sc_port = self.profile.sc_telemetry_port
        prev_sc_pw = self.profile.sc_telemetry_passphrase
        prev_sc_auto = self.profile.sc_auto_page_switch
        self.profile = create_default_profile()
        self.profile.twitch_channel = prev_tw_ch
        self.profile.twitch_client_id = prev_tw_id
        self.profile.twitch_client_secret = prev_tw_sec
        self.profile.show_viewers_on_active_scene = prev_tw_show
        self.profile.sc_telemetry_enabled = prev_sc_en
        self.profile.sc_telemetry_host = prev_sc_host
        self.profile.sc_telemetry_port = prev_sc_port
        self.profile.sc_telemetry_passphrase = prev_sc_pw
        self.profile.sc_auto_page_switch = prev_sc_auto
        self.twitch.configure(prev_tw_ch, prev_tw_id, prev_tw_sec)
        self.sc_telemetry.configure(prev_sc_en, prev_sc_host, prev_sc_port, prev_sc_pw)
        if self.current_page_index >= len(self.profile.pages):
            self.current_page_index = 0
        self.save_config()
        self._reset_dirty_cache()
        self.update_button_leds(force=True)
        self.request_render(force_full=True)
        self.log_event("Auto-configured profile for this PC's hardware, audio devices, and apps.")
        return self.profile

    def configure_twitch(
        self,
        channel: str,
        client_id: str,
        client_secret: str,
        show_on_active_scene: bool = True,
    ) -> None:
        """Update Twitch Helix API credentials/settings, persist config, and trigger refresh."""
        self.profile.twitch_channel = str(channel or "").strip()
        self.profile.twitch_client_id = str(client_id or "").strip()
        self.profile.twitch_client_secret = str(client_secret or "").strip()
        self.profile.show_viewers_on_active_scene = bool(show_on_active_scene)
        self._prev_twitch_live = None
        self._prev_twitch_error = ""
        self.twitch.configure(
            channel=self.profile.twitch_channel,
            client_id=self.profile.twitch_client_id,
            client_secret=self.profile.twitch_client_secret,
        )
        self.save_config()
        self.twitch.request_refresh(force=True)
        if not self.screen_sleeping:
            self.request_render(force_full=False)

    def _on_twitch_state_changed(self, state: TwitchViewerState) -> None:
        if state.last_error and state.last_error != self._prev_twitch_error:
            self.log_event(f"Twitch Helix ({state.channel or 'unconfigured'}) -> {state.last_error}")
        elif state.live and self._prev_twitch_live is not True:
            self.log_event(f"Twitch LIVE ({state.channel}) -> {state.viewer_count:,} viewers")
        elif not state.live and self._prev_twitch_live is True and not state.last_error:
            self.log_event(f"Twitch OFFLINE ({state.channel})")
        self._prev_twitch_live = state.live
        self._prev_twitch_error = state.last_error

        if not self.screen_sleeping:
            self.request_render(force_full=False)
        if self.on_status_changed:
            try:
                self.on_status_changed(
                    self.driver.connected,
                    self.driver.serial_number,
                    self.driver.firmware_version,
                )
            except Exception:
                pass

    def configure_sc_telemetry(
        self,
        enabled: bool,
        host: str = "127.0.0.1",
        port: int = 2942,
        passphrase: str = "",
        auto_page_switch: bool = False,
    ) -> None:
        """Update Star Citizen 5.0 gRPC telemetry settings, persist config, and reconnect."""
        self.profile.sc_telemetry_enabled = bool(enabled)
        self.profile.sc_telemetry_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
        self.profile.sc_telemetry_port = max(1, min(65535, int(port or 2942)))
        self.profile.sc_telemetry_passphrase = str(passphrase or "").strip()
        self.profile.sc_auto_page_switch = bool(auto_page_switch)
        self.sc_telemetry.configure(
            enabled=self.profile.sc_telemetry_enabled,
            host=self.profile.sc_telemetry_host,
            port=self.profile.sc_telemetry_port,
            passphrase=self.profile.sc_telemetry_passphrase,
        )
        self.save_config()
        if not self.screen_sleeping:
            self.request_render(force_full=False)

    def add_sc5_cockpit_pages(self) -> int:
        """Append SC 5.0 Pilot and Ship & Vitals cockpit pages if not already present. Returns pages added."""
        existing = {p.name.strip().lower() for p in self.profile.pages}
        added = 0
        for factory in (create_sc_pilot_page, create_sc_ship_vitals_page):
            pg = factory()
            if pg.name.strip().lower() not in existing:
                self.profile.pages.append(pg)
                existing.add(pg.name.strip().lower())
                added += 1
        if added > 0:
            self.save_config()
            self.log_event(f"Added {added} Star Citizen 5.0 telemetry cockpit page(s).")
            self.request_render(force_full=False)
        return added

    def _on_sc5_state_changed(self, snap: SCTelemetrySnapshot) -> None:
        if snap.connection_state != self._prev_sc5_conn_state:
            self._prev_sc5_conn_state = snap.connection_state
            if snap.connection_state == "CONNECTED":
                src = f" (passphrase: {snap.passphrase_source})" if snap.passphrase_source else ""
                self.log_event(
                    f"SC 5.0 Telemetry CONNECTED ({len(snap.triggerable_actions)} actions){src}"
                )
            elif snap.connection_state == "AUTH_REQUIRED":
                self.log_event(f"SC 5.0 Telemetry -> {snap.last_error or 'Passphrase required'}")
            elif snap.connection_state == "STALE":
                self.log_event("SC 5.0 Telemetry -> STALE (no fresh frames for 5s)")
        if not self.screen_sleeping:
            self.request_render(force_full=False)

    def _on_sc5_game_event(self, ev_name: str, snap: SCTelemetrySnapshot) -> None:
        if ev_name == "ACTOR_DEAD":
            if self._sc_incapacitated:
                self.clear_sc_incapacitated_alert(notify_starstream=False)
            if not self.is_sc_death_alert_active():
                self.trigger_sc_death_effect(
                    title="K.I.A. // FLATLINE",
                    subtitle=snap.location_short or "SIGNAL LOST",
                    vehicle=snap.vehicle_name,
                )
        elif ev_name == "ACTOR_DOWNED":
            if not self._sc_incapacitated:
                self.trigger_sc_incapacitated_alert(beacon=False, play_haptic=True)
        elif ev_name in ("ACTOR_RESPAWN", "ACTOR_SPAWN"):
            if self._sc_incapacitated:
                self.clear_sc_incapacitated_alert(notify_starstream=False)
            self._sc_death_alert_until = 0.0
            self.update_button_leds(force=True)
            self.request_render(force_full=False)

    def _find_sc_page_for_context(self, context_role: str) -> Optional[int]:
        """Match a StarDeck-style player context role to a configured page index."""
        role_patterns: dict[str, tuple[str, ...]] = {
            "pilot": ("sc: pilot", "pilot", "star citizen"),
            "gunner": ("sc: wep", "gunner", "sc: pilot", "star citizen"),
            "crew": ("sc: ship", "sc: pilot", "star citizen"),
            "mining": ("sc: mine", "mining", "sc: pilot"),
            "salvage": ("sc: salv", "salvage", "sc: pilot"),
            "scanning": ("sc: scan", "scan", "sc: pilot"),
            "on_foot": ("sc: self", "sc: on foot", "sc: ship & vitals", "star citizen"),
            "eva": ("sc: self", "sc: on foot", "sc: ship & vitals", "star citizen"),
        }
        patterns = role_patterns.get(context_role, ())
        for pat in patterns:
            for idx, pg in enumerate(self.profile.pages):
                if pat in pg.name.strip().lower():
                    return idx
        return None

    def _on_sc5_context_changed(self, context_role: str, snap: SCTelemetrySnapshot) -> None:
        if not self.profile.sc_auto_page_switch:
            return
        if context_role in ("offline", "menu"):
            return
        if self._sc_active_prompt is not None or self.is_sc_incapacitated_active() or self.is_sc_death_alert_active():
            return
        target_idx = self._find_sc_page_for_context(context_role)
        if target_idx is not None and target_idx != self.current_page_index:
            self.log_event(
                f"SC 5.0 Auto-Page -> {self.profile.pages[target_idx].name} (context: {context_role.upper()})"
            )
            self.set_page(target_idx)

    def _trigger_sc5_action_async(self, action_spec: str) -> None:
        """Invoke a Star Citizen 5.0 TriggerGameAction RPC off the input thread.

        Supports `action_name` or `action_name:hold_ms` (e.g. `v_invoke_ping:1200`).
        """
        raw = str(action_spec or "").strip()
        if not raw:
            return
        if ":" in raw:
            act_name, hold_str = raw.rsplit(":", 1)
            try:
                hold_ms = int(hold_str.strip())
            except ValueError:
                act_name, hold_ms = raw, 0
        else:
            act_name, hold_ms = raw, 0

        def _worker() -> None:
            ok, detail = self.sc_telemetry.trigger_action(act_name.strip(), hold_ms=hold_ms)
            if ok:
                suffix = f" (hold {hold_ms}ms)" if hold_ms > 0 else ""
                self.log_event(f"SC 5.0 Action -> {act_name.strip()}{suffix} [OK]")
            else:
                self.log_event(f"SC 5.0 Action -> {act_name.strip()} [{detail}]")

        threading.Thread(target=_worker, name="LinuxDeckSC5Action", daemon=True).start()

    def request_render(self, force_full: bool = False) -> None:
        """Signal the dedicated render thread to push dirty tiles without blocking the caller."""
        if force_full:
            self._force_full_render = True
        self._render_event.set()

    def is_shift_modifier_active(self) -> bool:
        """Return True while the Circle (Button 0) hardware modifier is held down."""
        return self._btn0_held

    def is_shift_overlay_visible(self, now: Optional[float] = None) -> bool:
        """Return True when Button 0 has been held long enough to show the Shift Layer screen legend."""
        if not self._btn0_held or not self.profile.shift_buttons:
            return False
        ts = time.monotonic() if now is None else now
        return (ts - self._btn0_pressed_at) >= self._btn0_overlay_delay_sec

    def start(self) -> None:
        """Start the controller daemon, render worker, and connect to hardware."""
        if self._running:
            return
        self._running = True

        self._render_thread = threading.Thread(
            target=self._render_worker_loop, name="LinuxDeckRenderer", daemon=True
        )
        self._render_thread.start()

        if self.driver.connect():
            self._initialize_hardware()
        else:
            self.render_all(push_to_hardware=False)

        self._loop_thread = threading.Thread(
            target=self._daemon_loop, name="LinuxDeckLoop", daemon=True
        )
        self._loop_thread.start()

        self._sc_poll_thread = threading.Thread(
            target=self._sc_telemetry_loop, name="LinuxDeckStarStream", daemon=True
        )
        self._sc_poll_thread.start()

        self.twitch.start()
        self.sc_telemetry.start()

    def stop(self) -> None:
        """Stop the controller daemon and disconnect cleanly."""
        self._running = False
        self._haptic_seq_id += 1
        self._render_event.set()
        self.sc_telemetry.stop()
        self.twitch.stop()
        if self._render_thread and self._render_thread.is_alive():
            if threading.current_thread() is not self._render_thread:
                self._render_thread.join(timeout=0.5)
        if self._loop_thread and self._loop_thread.is_alive():
            if threading.current_thread() is not self._loop_thread:
                self._loop_thread.join(timeout=0.5)
        self.media.close()
        self.driver.disconnect()

    def save_config(self) -> None:
        save_profile(self.profile)

    def _reset_dirty_cache(self) -> None:
        self._sent_key_bytes = [b""] * 12
        self._sent_strip_bytes = [b""] * 6
        self._sent_button_leds = [None] * 8

    def _initialize_hardware(self) -> None:
        self._reset_dirty_cache()
        self.driver.set_brightness(self.profile.brightness)
        self.update_button_leds(force=True)
        self.request_render(force_full=True)
        if self.on_status_changed:
            try:
                self.on_status_changed(
                    self.driver.connected,
                    self.driver.serial_number,
                    self.driver.firmware_version,
                )
            except Exception:
                pass

    def _on_hw_connection_changed(self, connected: bool) -> None:
        self.log_event(f"Hardware {'connected' if connected else 'disconnected'}")
        if self.on_status_changed:
            try:
                self.on_status_changed(
                    connected,
                    self.driver.serial_number,
                    self.driver.firmware_version,
                )
            except Exception:
                pass

    def _render_worker_loop(self) -> None:
        """Dedicated coalescing render worker so input handlers never block on serial pixel writes."""
        while self._running:
            self._render_event.wait()
            if not self._running:
                break
            self._render_event.clear()
            force = self._force_full_render
            self._force_full_render = False
            try:
                self.render_all(push_to_hardware=True, force_full=force)
            except Exception as exc:
                logger.debug("Render worker error: %s", exc)

    def _process_sc_state_payload(self, state: dict, now_wall: Optional[float] = None) -> None:
        """Process a state snapshot from StarStream, triggering haptics and alerts for new events."""
        if not isinstance(state, dict):
            return
        wall_ts = time.time() if now_wall is None else now_wall
        sc_twitch = str(state.get("twitch_channel") or "").strip()
        if sc_twitch:
            self.twitch.set_auto_channel(sc_twitch)
        prev_auec = self.sc_state.get("session_auec") if self.sc_state else None
        prev_wallet_auec = self.sc_state.get("wallet_auec") if self.sc_state else None
        prev_ship = self.sc_state.get("ship") if self.sc_state else None
        prev_qstate = self.sc_state.get("quantum_state") if self.sc_state else None
        self.sc_state = state

        if (
            not self.screen_sleeping
            and self.current_page_index == self.find_star_citizen_page_index()
            and (
                state.get("session_auec") != prev_auec
                or state.get("wallet_auec") != prev_wallet_auec
                or state.get("ship") != prev_ship
                or state.get("quantum_state") != prev_qstate
            )
        ):
            self.request_render(force_full=False)

        ev = state.get("last_deck_event")
        raw_deck_events = state.get("deck_events")
        active_prompt = state.get("active_prompt")

        events_list: list[dict] = []
        if isinstance(raw_deck_events, list) and raw_deck_events:
            events_list = [e for e in raw_deck_events if isinstance(e, dict)]
        elif isinstance(ev, dict):
            events_list = [ev]

        max_seq = max((int(e.get("seq", 0)) for e in events_list), default=0)

        if self._sc_last_event_seq < 0:
            self._sc_last_event_seq = max_seq
            if bool(state.get("incapacitated")):
                self.trigger_sc_incapacitated_alert(
                    beacon=bool(state.get("incapacitated_beacon")),
                    since_wall=float(state.get("incapacitated_since") or wall_ts),
                    play_haptic=True,
                )
            if isinstance(active_prompt, dict) and active_prompt.get("title"):
                self.trigger_sc_prompt_alert(active_prompt)
            return

        # Handle StarStream service restart where sequence counter reset to 0 or a lower value
        if not events_list and self._sc_last_event_seq > 0:
            self._sc_last_event_seq = 0
        elif 0 < max_seq < self._sc_last_event_seq:
            self._sc_last_event_seq = 0

        new_events = sorted(
            (e for e in events_list if int(e.get("seq", 0)) > self._sc_last_event_seq),
            key=lambda item: int(item.get("seq", 0)),
        )
        if new_events:
            self._sc_last_event_seq = max(int(e.get("seq", 0)) for e in new_events)
            recent_events = [
                e for e in new_events if (wall_ts - float(e.get("ts") or 0.0)) <= 15.0
            ]
            batch_types = {str(e.get("type") or "") for e in recent_events}
            for item in recent_events:
                ev_type = str(item.get("type") or "")
                if ev_type == "player_death":
                    if self._sc_incapacitated:
                        self.clear_sc_incapacitated_alert(notify_starstream=False)
                    self.trigger_sc_death_effect(
                        title=str(item.get("title") or "K.I.A. // FLATLINE"),
                        subtitle=str(item.get("subtitle") or "SIGNAL LOST"),
                        vehicle=str(item.get("vehicle") or ""),
                    )
                elif ev_type == "incapacitated_started":
                    self._sc_incap_dismissed_since_wall = 0.0
                    self.trigger_sc_incapacitated_alert(
                        beacon=bool(item.get("beacon") or state.get("incapacitated_beacon")),
                        since_wall=float(item.get("since") or state.get("incapacitated_since") or wall_ts),
                        play_haptic=True,
                    )
                elif ev_type == "incapacitated_updated":
                    if self._sc_incapacitated:
                        new_beacon = bool(item.get("beacon") or state.get("incapacitated_beacon"))
                        if new_beacon != self._sc_incap_beacon:
                            self._sc_incap_beacon = new_beacon
                            self.request_render(force_full=False)
                elif ev_type == "incapacitated_cleared":
                    self._sc_incap_dismissed_since_wall = 0.0
                    self.clear_sc_incapacitated_alert(notify_starstream=False)
                elif ev_type == "prompt_shown":
                    p_data = active_prompt if isinstance(active_prompt, dict) else item
                    self.trigger_sc_prompt_alert(p_data)
                elif ev_type == "prompt_cleared":
                    self.clear_sc_prompt_alert(restore_page=True)
                elif ev_type in SC_NOTIFICATION_PATTERNS:
                    if ev_type == "auec_awarded" and "contract_complete" in batch_types:
                        title = str(item.get("title") or "aUEC CREDITED")
                        subtitle = str(item.get("subtitle") or "")
                        self.log_event(f"Star Citizen Notification -> {title} // {subtitle}")
                        continue
                    self.trigger_sc_notification(ev_type, item)

        incap_flag = bool(state.get("incapacitated"))
        incap_since = float(state.get("incapacitated_since") or 0.0)
        incap_beacon = bool(state.get("incapacitated_beacon"))
        if incap_flag:
            if not self._sc_incapacitated:
                if (
                    self._sc_incap_dismissed_since_wall <= 0.0
                    or incap_since <= 0.0
                    or abs(incap_since - self._sc_incap_dismissed_since_wall) > 0.01
                ):
                    self.trigger_sc_incapacitated_alert(
                        beacon=incap_beacon,
                        since_wall=incap_since or wall_ts,
                        play_haptic=True,
                    )
            else:
                if incap_beacon != self._sc_incap_beacon:
                    self._sc_incap_beacon = incap_beacon
                    self.request_render(force_full=False)
                if incap_since > 0.0 and abs(incap_since - self._sc_incap_since_wall) > 0.5:
                    self._sc_incap_since_wall = incap_since
        elif self._sc_incapacitated:
            self._sc_incap_dismissed_since_wall = 0.0
            self.clear_sc_incapacitated_alert(notify_starstream=False)

        if isinstance(active_prompt, dict) and active_prompt.get("title"):
            if self._sc_active_prompt is None or (
                active_prompt.get("notif_id") != self._sc_active_prompt.get("notif_id")
                or active_prompt.get("title") != self._sc_active_prompt.get("title")
                or active_prompt.get("subtitle") != self._sc_active_prompt.get("subtitle")
            ):
                self.trigger_sc_prompt_alert(active_prompt)
        elif self._sc_active_prompt is not None and not active_prompt:
            self.clear_sc_prompt_alert(restore_page=True)

    def _sc_telemetry_loop(self) -> None:
        """Background poller that syncs live Star Citizen telemetry events from StarStream."""
        while self._running:
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:8765/api/state",
                    headers={"Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=0.35) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                state = payload.get("state") or {}
                self._process_sc_state_payload(state)
            except Exception:
                pass

            time.sleep(0.20)

    def trigger_starstream_action(self, action_name: str, **kwargs) -> None:
        """Trigger an action on StarStream (e.g. toggle_mode, toggle_hosas, toggle_ship_lock)."""
        payload = {"action": action_name, **kwargs}
        self._notify_starstream_action(payload)

    def _notify_starstream_action(self, action_payload: dict) -> None:
        """Non-blocking notification back to StarStream when a prompt or HUD action occurs."""
        def _send() -> None:
            try:
                body = json.dumps(action_payload).encode("utf-8")
                act_name = str(action_payload.get("action") or "")
                url = f"http://127.0.0.1:8765/api/action?action={act_name}" if act_name else "http://127.0.0.1:8765/api/action"
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=0.45):
                    pass
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def is_sc_death_alert_active(self, now: Optional[float] = None) -> bool:
        if self._sc_death_alert_until <= 0.0:
            return False
        ts = time.monotonic() if now is None else now
        if ts >= self._sc_death_alert_until:
            self._sc_death_alert_until = 0.0
            return False
        return True

    def is_sc_incapacitated_active(self, now: Optional[float] = None) -> bool:
        return self._sc_incapacitated and not self.is_sc_death_alert_active(now)

    def is_sc_incap_regen_confirm_pending(self, now: Optional[float] = None) -> bool:
        """Return True if the 2-tap safety confirmation for Regenerate (Hold Backspace) is armed."""
        if self._sc_incap_regen_confirm_armed_at <= 0.0:
            return False
        ts = time.monotonic() if now is None else now
        if (ts - self._sc_incap_regen_confirm_armed_at) > self._sc_incap_regen_confirm_timeout:
            self._sc_incap_regen_confirm_armed_at = 0.0
            return False
        return True

    def trigger_sc_incapacitated_alert(
        self,
        beacon: bool = False,
        since_wall: float = 0.0,
        play_haptic: bool = True,
        now: Optional[float] = None,
    ) -> None:
        """Latch a persistent Incapacitated / Downed medical alert screen with interactive rescue controls."""
        if self.screen_sleeping:
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)

        mono_ts = time.monotonic() if now is None else now
        was_active = self._sc_incapacitated
        self._sc_incapacitated = True
        self._sc_incap_beacon = bool(beacon)
        self._sc_incap_since_wall = since_wall if since_wall > 0.0 else time.time()
        if not was_active:
            self._sc_incap_started_mono = mono_ts
            self._sc_incap_last_reminder = mono_ts
            self._sc_incap_beacon_sending_until = 0.0
            self._sc_incap_regen_confirm_armed_at = 0.0
            self._sc_incap_regenerating_until = 0.0
            self.log_event("Star Citizen INCAPACITATED Alert -> persistent trauma controls active")
            if play_haptic:
                self.play_haptic_pattern(SC_HAPTIC_DANGER)

        self.update_button_leds(force=True, now=mono_ts)
        self.request_render(force_full=False)

    def clear_sc_incapacitated_alert(self, notify_starstream: bool = False) -> None:
        """Clear the persistent Incapacitated alert and optionally notify StarStream (also clearing VKB LEDs)."""
        if not self._sc_incapacitated and not notify_starstream:
            return
        if notify_starstream:
            self._sc_incap_dismissed_since_wall = (
                self._sc_incap_since_wall if self._sc_incap_since_wall > 0.0 else time.time()
            )
            self._notify_starstream_action({"action": "clear_incapacitated", "reason": "deck_dismissed"})

        was_active = self._sc_incapacitated
        self._sc_incapacitated = False
        self._sc_incap_beacon = False
        self._sc_incap_since_wall = 0.0
        self._sc_incap_beacon_sending_until = 0.0
        self._sc_incap_regen_confirm_armed_at = 0.0
        self._sc_incap_regenerating_until = 0.0
        self._sc_incap_last_reminder = 0.0
        self._haptic_seq_id += 1
        if was_active:
            self.log_event("Star Citizen INCAPACITATED Alert cleared")
        self.update_button_leds(force=True)
        self.request_render(force_full=False)

    def check_sc_incap_reminder(self, now: Optional[float] = None) -> bool:
        """Emit a heartbeat reminder vibration every 8s while incapacitated."""
        ts = time.monotonic() if now is None else now
        if not self.is_sc_incapacitated_active(ts) or self._sc_active_prompt is not None:
            return False
        if self._sc_incap_last_reminder <= 0.0:
            self._sc_incap_last_reminder = ts
            return False
        if (ts - self._sc_incap_last_reminder) >= self._sc_incap_reminder_interval:
            self._sc_incap_last_reminder = ts
            self.play_haptic_pattern(SC_HAPTIC_INCAP_REMINDER)
            return True
        return False

    def _handle_sc_incap_key(self, key_index: int, now: Optional[float] = None) -> None:
        """Handle interactive touchscreen key presses on the Incapacitated emergency screen."""
        ts = time.monotonic() if now is None else now
        if key_index not in (6, 10) and self._sc_incap_regen_confirm_armed_at > 0.0:
            self._sc_incap_regen_confirm_armed_at = 0.0

        if key_index in (4, 8):
            self._sc_incap_beacon = True
            self._sc_incap_beacon_sending_until = ts + 2.15
            if self.profile.haptics_enabled and self.driver.connected:
                self.driver.vibrate(HAPTIC_MEDIUM)
            self.log_event("Star Citizen Rescue Beacon -> holding M (2.1s) via LinuxDeck")
            self.media.send_keybind_async("Hold2.1:m")
            self._notify_starstream_action({"action": "incapacitated_beacon"})
        elif key_index == 5:
            self.media.send_keybind_async("LBracket")
            if self._sc_active_prompt is not None:
                self.log_event("Accepted Star Citizen prompt via LinuxDeck [")
                self._notify_starstream_action({"action": "prompt_response", "response": "accepted"})
                self.clear_sc_prompt_alert(restore_page=False)
            else:
                self.log_event("Sent Accept [ (Party / Medic Invite) while incapacitated")
        elif key_index == 9:
            if self._sc_active_prompt is not None:
                self.media.send_keybind_async("RBracket")
                self.log_event("Declined Star Citizen prompt via LinuxDeck ]")
                self._notify_starstream_action({"action": "prompt_response", "response": "declined"})
                self.clear_sc_prompt_alert(restore_page=False)
            else:
                self.media.send_keybind_async("F12")
                self.log_event("Toggled Star Citizen Chat HUD (F12) while incapacitated")
        elif key_index in (6, 10):
            if self.is_sc_incap_regen_confirm_pending(ts):
                if (ts - self._sc_incap_regen_confirm_armed_at) >= 0.08:
                    self._sc_incap_regen_confirm_armed_at = 0.0
                    self._sc_incap_regenerating_until = ts + 2.35
                    if self.profile.haptics_enabled and self.driver.connected:
                        self.driver.vibrate(HAPTIC_LONG)
                    self.log_event("Confirmed Star Citizen Regenerate -> holding Backspace (2.3s) via LinuxDeck")
                    self.media.send_keybind_async("Hold2.3:Backspace")
                    self._notify_starstream_action({"action": "incapacitated_regenerate"})
            else:
                self._sc_incap_regen_confirm_armed_at = ts
                if self.profile.haptics_enabled and self.driver.connected:
                    self.driver.vibrate(HAPTIC_MEDIUM)
                self.log_event("Armed Regenerate (Backspace) -> tap Regenerate again within 3.5s to confirm.")
        elif key_index in (7, 11):
            self.log_event("Dismissed Incapacitated Alert via LinuxDeck (clearing Deck + VKB)")
            self.clear_sc_incapacitated_alert(notify_starstream=True)
            return

        self.update_button_leds(now=ts)
        self.request_render(force_full=False)

    def find_star_citizen_page_index(self) -> int:
        for idx, page in enumerate(self.profile.pages):
            if "star citizen" in page.name.lower():
                return idx
        for idx, page in enumerate(self.profile.pages):
            for k in page.keys:
                if k.action_type.lower() == "keybind" and k.param in ("LBracket", "RBracket"):
                    return idx
        return min(4, max(0, len(self.profile.pages) - 1))

    def trigger_sc_notification(self, ev_type: str, ev: dict) -> None:
        """Trigger haptic feedback and log an incoming Star Citizen notification event."""
        pattern = SC_NOTIFICATION_PATTERNS.get(ev_type)
        if not pattern:
            return
        if self.screen_sleeping:
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)

        title = str(ev.get("title") or ev_type.replace("_", " ").upper())
        subtitle = str(ev.get("subtitle") or "")
        detail = f"{title} // {subtitle}" if subtitle else title
        self.log_event(f"Star Citizen Notification -> {detail}")

        self.play_haptic_pattern(pattern)
        if not self.screen_sleeping:
            self.request_render(force_full=False)

    def trigger_sc_death_effect(
        self,
        title: str = "K.I.A. // FLATLINE",
        subtitle: str = "SIGNAL LOST",
        vehicle: str = "",
    ) -> None:
        """Flash a tactical crimson K.I.A. / Vessel Destruction alert across LinuxDeck."""
        if self.screen_sleeping:
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)

        self._sc_death_title = title
        self._sc_death_subtitle = subtitle
        self._sc_death_vehicle = vehicle
        self._sc_death_alert_until = time.monotonic() + 5.5
        self._sc_had_death_alert = True
        v_str = f" ({vehicle})" if vehicle else ""
        self.log_event(f"Star Citizen K.I.A. Alert -> {title} // {subtitle}{v_str}")

        self.play_haptic_pattern(SC_HAPTIC_DEATH)

        self.update_button_leds(force=True)
        self.request_render(force_full=False)

    def trigger_sc_prompt_alert(self, prompt: Optional[dict], now: Optional[float] = None) -> None:
        """Switch to the Star Citizen page, pulse Accept [ / Decline ] tiles, and vibrate."""
        if not isinstance(prompt, dict):
            return
        if self.screen_sleeping:
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)

        sc_page = self.find_star_citizen_page_index()
        if self.current_page_index != sc_page:
            if self._sc_pre_prompt_page is None:
                self._sc_pre_prompt_page = self.current_page_index
            self.set_page(sc_page)
            self.log_event(
                f"Star Citizen {prompt.get('title', 'PROMPT')} -> auto-switched to Page {sc_page + 1} (Star Citizen)"
            )
        else:
            self.log_event(
                f"Star Citizen {prompt.get('title', 'PROMPT')} -> highlighting Accept [ & Decline ]"
            )

        self._sc_active_prompt = dict(prompt)
        self._sc_prompt_last_reminder = time.monotonic() if now is None else now
        self.play_haptic_pattern(SC_HAPTIC_PROMPT_ARRIVAL)

        self.update_button_leds(force=True)
        self.request_render(force_full=False)

    def check_sc_prompt_reminder(self, now: Optional[float] = None) -> bool:
        """Emit a periodic reminder vibration while an interactive Star Citizen [ / ] prompt is awaiting response."""
        if self._sc_active_prompt is None:
            return False
        ts = time.monotonic() if now is None else now
        if self.is_sc_death_alert_active(ts):
            return False
        if self._sc_prompt_last_reminder <= 0.0:
            self._sc_prompt_last_reminder = ts
            return False
        if (ts - self._sc_prompt_last_reminder) >= self._sc_prompt_reminder_interval:
            self._sc_prompt_last_reminder = ts
            self.play_haptic_pattern(SC_HAPTIC_PROMPT_REMINDER)
            return True
        return False

    def clear_sc_prompt_alert(self, restore_page: bool = True) -> None:
        if self._sc_active_prompt is None:
            return
        self._sc_active_prompt = None
        self._sc_prompt_last_reminder = 0.0
        self._haptic_seq_id += 1
        if restore_page and self._sc_pre_prompt_page is not None:
            prev = self._sc_pre_prompt_page
            self._sc_pre_prompt_page = None
            if 0 <= prev < len(self.profile.pages):
                self.log_event(f"Prompt resolved -> restoring previous Page {prev + 1}")
                self.set_page(prev)
        else:
            self._sc_pre_prompt_page = None
        self.update_button_leds(force=True)
        self.request_render(force_full=False)

    def _daemon_loop(self) -> None:
        last_poll = 0.0
        while self._running:
            now = time.monotonic()

            if not self.driver.connected:
                if (now - last_poll) >= 2.0:
                    last_poll = now
                    if self.driver.connect():
                        self._initialize_hardware()
                time.sleep(0.25)
                continue

            if self._obs_stream_confirm_armed_at > 0.0 and not self.is_obs_stream_confirm_pending(now):
                self.log_event("OBS Stream confirmation timed out (cancelled).")
                try:
                    self.update_button_leds(force=False, now=now)
                    if not self.screen_sleeping:
                        self.request_render(force_full=False)
                except Exception as exc:
                    logger.debug("Confirmation expiry update error: %s", exc)

            if self._sc_incap_regen_confirm_armed_at > 0.0 and not self.is_sc_incap_regen_confirm_pending(now):
                self.log_event("Regenerate confirmation timed out (cancelled).")
                try:
                    if not self.screen_sleeping:
                        self.request_render(force_full=False)
                except Exception as exc:
                    logger.debug("Regenerate confirm expiry error: %s", exc)

            death_active = self.is_sc_death_alert_active(now)
            incap_active = self.is_sc_incapacitated_active(now)
            if self._sc_had_death_alert and not death_active:
                self._sc_had_death_alert = False
                try:
                    self.update_button_leds(force=True, now=now)
                    if not self.screen_sleeping:
                        self.request_render(force_full=False)
                except Exception as exc:
                    logger.debug("Death alert expiry update error: %s", exc)

            if self._sc_active_prompt is not None and not death_active:
                try:
                    self.check_sc_prompt_reminder(now)
                except Exception as exc:
                    logger.debug("Prompt reminder vibration error: %s", exc)
            elif incap_active:
                try:
                    self.check_sc_incap_reminder(now)
                except Exception as exc:
                    logger.debug("Incapacitated reminder vibration error: %s", exc)

            is_live_or_rec = (
                self.obs.streaming
                or self.obs.recording
                or self.obs.starting_stream
                or self.obs.starting_record
            )
            if (
                death_active
                or incap_active
                or self._sc_active_prompt is not None
                or is_live_or_rec
                or self._btn0_held
                or self._has_overflowing_text
            ) and (now - self._sc_last_anim_render) >= 0.10:
                self._sc_last_anim_render = now
                if not self.screen_sleeping:
                    self.request_render(force_full=False)

            if (now - last_poll) >= 1.0:
                last_poll = now
                try:
                    self.audio.refresh(force=False)
                    self.telemetry.poll(force=True)
                    self.media.poll_media(force=False)
                    self.obs.poll_status()
                    self.sc_telemetry.check_stale(now)
                    if self.obs.streaming and not self._prev_obs_streaming:
                        self.twitch.request_refresh(force=True)
                    self._prev_obs_streaming = self.obs.streaming
                    if not self.screen_sleeping:
                        self.request_render(force_full=False)
                    self.update_button_leds(force=False, now=now)
                    if self.on_status_changed:
                        self.on_status_changed(
                            self.driver.connected,
                            self.driver.serial_number,
                            self.driver.firmware_version,
                        )
                except Exception as exc:
                    logger.debug("Periodic update error: %s", exc)
            elif (
                self.obs.streaming
                or self.obs.recording
                or self.obs.starting_stream
                or self.obs.starting_record
                or self.is_obs_stream_confirm_pending(now)
                or death_active
                or incap_active
                or self._sc_active_prompt is not None
                or self._btn0_held
            ):
                try:
                    self.update_button_leds(force=False, now=now)
                except Exception as exc:
                    logger.debug("LED pulse update error: %s", exc)

            time.sleep(0.06)

    # -------------------------------------------------------------------------
    # Hardware Event Handlers (Zero-Blocking Fast Path)
    # -------------------------------------------------------------------------

    def _on_hw_button(self, btn_idx: int, pressed: bool, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now

        # Circle (Button 0): tap for normal action, hold + Button 1..7 for Shift shortcut bank
        if btn_idx == 0 and self.profile.shift_buttons:
            if pressed:
                if self.profile.haptics_enabled:
                    self.driver.vibrate(HAPTIC_SHORT)
                if self.screen_sleeping:
                    self.screen_sleeping = False
                    self.driver.set_brightness(self.profile.brightness)
                if self.is_sc_death_alert_active():
                    self._sc_death_alert_until = 0.0
                    self._sc_had_death_alert = False
                    self.update_button_leds(force=True, now=ts)
                    self.request_render(force_full=False)
                    return
                self._btn0_held = True
                self._btn0_pressed_at = ts
                self._btn0_used_as_modifier = False
                self.update_button_leds(force=True, now=ts)
                self.request_render(force_full=False)
            else:
                if not self._btn0_held:
                    return
                used = self._btn0_used_as_modifier
                held_dur = ts - self._btn0_pressed_at
                self._btn0_held = False
                self._btn0_used_as_modifier = False
                if not used and held_dur < self._btn0_tap_max_sec and self.profile.buttons:
                    bcfg = self.profile.buttons[0]
                    self.log_event(
                        f"Button 0 ({bcfg.label}) tapped -> {bcfg.action_type}:{bcfg.param}"
                    )
                    self._execute_button_or_key_action(bcfg.action_type, bcfg.param, now=ts)
                self.update_button_leds(force=True, now=ts)
                self.request_render(force_full=False)
            return

        if not pressed:
            return

        if self.screen_sleeping:
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)

        if self.is_sc_death_alert_active():
            if self.profile.haptics_enabled:
                self.driver.vibrate(HAPTIC_SHORT)
            self._sc_death_alert_until = 0.0
            self._sc_had_death_alert = False
            self.update_button_leds(force=True, now=ts)
            self.request_render(force_full=False)
            return

        # Shifted chord: Circle (Button 0) held + Button 1..7
        if self._btn0_held and 0 < btn_idx < len(self.profile.shift_buttons):
            self._btn0_used_as_modifier = True
            scfg = self.profile.shift_buttons[btn_idx]
            if self.profile.haptics_enabled:
                self.driver.vibrate(HAPTIC_MEDIUM)
            self.log_event(
                f"Shift + Button {btn_idx} ({scfg.label}) -> {scfg.action_type}:{scfg.param}"
            )
            self._execute_button_or_key_action(scfg.action_type, scfg.param, now=ts)
            self.update_button_leds(force=True, now=ts)
            self.request_render(force_full=False)
            return

        if self.profile.haptics_enabled:
            self.driver.vibrate(HAPTIC_SHORT)

        if self._sc_active_prompt is not None and btn_idx in (3, 4):
            if btn_idx == 3:
                self.log_event("Accepted Star Citizen prompt via physical Button 3 [Accept]")
                self.media.send_keybind_async("LBracket")
                self._notify_starstream_action({"action": "prompt_response", "response": "accepted"})
                self.clear_sc_prompt_alert(restore_page=True)
                return
            elif btn_idx == 4:
                self.log_event("Declined Star Citizen prompt via physical Button 4 [Decline]")
                self.media.send_keybind_async("RBracket")
                self._notify_starstream_action({"action": "prompt_response", "response": "declined"})
                self.clear_sc_prompt_alert(restore_page=True)
                return

        if not (0 <= btn_idx < len(self.profile.buttons)):
            return
        bcfg = self.profile.buttons[btn_idx]
        self.log_event(f"Button {btn_idx} ({bcfg.label}) pressed -> {bcfg.action_type}:{bcfg.param}")
        self._execute_button_or_key_action(bcfg.action_type, bcfg.param, now=ts)
        self.update_button_leds(now=ts)
        self.request_render()

    def _on_hw_dial_press(self, dial_idx: int, pressed: bool) -> None:
        if not pressed:
            return
        if not (0 <= dial_idx < len(self.profile.dials)):
            return
        dcfg = self.profile.dials[dial_idx]
        at = dcfg.action_type.lower()

        if self.profile.haptics_enabled:
            self.driver.vibrate(HAPTIC_SHORT)

        self.log_event(f"Dial {dial_idx} ({dcfg.label}) pressed -> {dcfg.action_type}:{dcfg.param}")

        if at == "audio":
            if self.audio.resolve_target(dcfg.param) is None and (
                self.audio.is_easyeffects_target(dcfg.param)
                or self.audio.is_easyeffects_target(dcfg.label)
            ):
                self.log_event(f"Dial {dial_idx} ({dcfg.label}) is IDLE -> launching EasyEffects")
                self.audio.launch_easyeffects()
            else:
                self.audio.toggle_mute(dcfg.param)
            self.update_button_leds()
            self.request_render()
        elif at == "brightness":
            self.screen_sleeping = not self.screen_sleeping
            self.driver.set_brightness(0 if self.screen_sleeping else self.profile.brightness)
            self.request_render()
        elif at == "page_cycle":
            self.set_page((self.current_page_index + 1) % len(self.profile.pages))
        elif at == "sc_dial":
            mode = (dcfg.param or "flight").strip().lower()
            if mode == "speed_limiter":
                self._trigger_sc5_action_async("v_ifcs_speed_limiter_toggle")
            elif mode == "operator_mode":
                self._trigger_sc5_action_async("v_master_mode_cycle")
            elif mode == "scan_focus":
                self._trigger_sc5_action_async("v_scanning_trigger_scan:1500")
            else:
                tabs = SC_DIAL_MODES.get(mode, ("SC", ["speed"]))[1]
                cur = self._sc_dial_tabs.get(dial_idx, 0) % max(1, len(tabs))
                if tabs and tabs[cur] == "g_meter":
                    self._trigger_sc5_action_async("v_ifcs_reset_gmeter_max")
                elif tabs:
                    self._sc_dial_tabs[dial_idx] = (cur + 1) % len(tabs)
                    self.log_event(f"SC 5.0 Dial {dial_idx} -> {tabs[self._sc_dial_tabs[dial_idx]].upper()}")
            self.request_render()

    def _on_hw_dial_rotate(self, dial_idx: int, delta: int) -> None:
        if not (0 <= dial_idx < len(self.profile.dials)):
            return
        dcfg = self.profile.dials[dial_idx]
        at = dcfg.action_type.lower()
        step = dcfg.step * delta

        if at == "audio":
            ep = self.audio.adjust_volume(dcfg.param, step)
            vol_str = f"{int(round(ep.volume * 100))}%" if ep else "?"
            self.log_event(f"Dial {dial_idx} ({dcfg.label}) rotated {delta:+d} -> {vol_str}")
            self.request_render()
        elif at == "brightness":
            self.screen_sleeping = False
            self.profile.brightness = max(1, min(10, self.profile.brightness + delta))
            self.driver.set_brightness(self.profile.brightness)
            self.log_event(f"Brightness set to {self.profile.brightness}/10")
            self.request_render()
        elif at == "page_cycle":
            new_page = (self.current_page_index + (1 if delta > 0 else -1)) % len(self.profile.pages)
            self.set_page(new_page)
        elif at == "sc_dial":
            mode = (dcfg.param or "flight").strip().lower()
            if mode == "speed_limiter":
                act = "v_ifcs_speed_limiter_up:150" if delta > 0 else "v_ifcs_speed_limiter_down:150"
                self._trigger_sc5_action_async(act)
            elif mode == "operator_mode":
                act = "v_operator_mode_cycle_forward" if delta > 0 else "v_operator_mode_cycle_back"
                self._trigger_sc5_action_async(act)
            elif mode == "scan_focus":
                act = "v_inc_scan_focus_level" if delta > 0 else "v_dec_scan_focus_level"
                self._trigger_sc5_action_async(act)
            else:
                tabs = SC_DIAL_MODES.get(mode, ("SC", ["speed"]))[1]
                if tabs:
                    cur = self._sc_dial_tabs.get(dial_idx, 0)
                    nxt = (cur + (1 if delta > 0 else -1)) % len(tabs)
                    self._sc_dial_tabs[dial_idx] = nxt
                    self.log_event(f"SC 5.0 Dial {dial_idx} -> {tabs[nxt].upper()}")
            self.request_render()

    def _on_hw_touch(self, ev: TouchEvent) -> None:
        if self.screen_sleeping and ev.phase == "start":
            self.screen_sleeping = False
            self.driver.set_brightness(self.profile.brightness)
            return

        if ev.region == "center" and ev.key_index is not None:
            k_idx = ev.key_index
            if ev.phase == "start":
                if self.is_sc_death_alert_active():
                    self._sc_death_alert_until = 0.0
                    self._sc_had_death_alert = False
                    if self.profile.haptics_enabled:
                        self.driver.vibrate(HAPTIC_SHORT)
                    self.update_button_leds(force=True)
                    self.request_render(force_full=False)
                    return

                self._pressed_keys.add(k_idx)
                if self.profile.haptics_enabled:
                    self.driver.vibrate(HAPTIC_SHORT)
                if self.is_sc_incapacitated_active():
                    self._handle_sc_incap_key(k_idx)
                    return
                if self.is_shift_overlay_visible() and 5 <= k_idx <= 11:
                    s_idx = k_idx - 4
                    if s_idx < len(self.profile.shift_buttons):
                        self._btn0_used_as_modifier = True
                        scfg = self.profile.shift_buttons[s_idx]
                        self.log_event(
                            f"Shift Touch [0+{s_idx}] ({scfg.label}) -> {scfg.action_type}:{scfg.param}"
                        )
                        self._execute_button_or_key_action(scfg.action_type, scfg.param)
                        self.update_button_leds(force=True)
                        self.request_render()
                        return
                page = self.profile.pages[self.current_page_index]
                kcfg = page.keys[k_idx]
                self.log_event(f"Touch Key {k_idx} ({kcfg.title}) -> {kcfg.action_type}:{kcfg.param}")
                self._execute_button_or_key_action(kcfg.action_type, kcfg.param)
                self.update_button_leds()
                self.request_render()
            elif ev.phase == "end":
                if k_idx in self._pressed_keys:
                    self._pressed_keys.discard(k_idx)
                    self.request_render()

        elif ev.region in ("left", "right") and ev.strip_index is not None and ev.phase == "start":
            if self.profile.haptics_enabled:
                self.driver.vibrate(HAPTIC_SHORT)
            self._on_hw_dial_press(ev.strip_index, True)

    def _on_hw_swipe(self, direction: str) -> None:
        if self.profile.haptics_enabled:
            self.driver.vibrate(HAPTIC_MEDIUM)
        if direction == "left":
            new_page = (self.current_page_index + 1) % len(self.profile.pages)
        else:
            new_page = (self.current_page_index - 1) % len(self.profile.pages)
        self.log_event(f"Swipe {direction} -> switching to Page {new_page + 1}")
        self.set_page(new_page)

    # -------------------------------------------------------------------------
    # Action Execution
    # -------------------------------------------------------------------------

    def set_page(self, page_index: int) -> None:
        if 0 <= page_index < len(self.profile.pages):
            self.current_page_index = page_index
            self.update_button_leds()
            self.request_render()
            if self.on_page_changed:
                try:
                    self.on_page_changed(page_index)
                except Exception:
                    pass

    def trigger_key(self, key_index: int) -> None:
        """Trigger a center key action (from GUI click or hardware touch)."""
        if self.is_sc_death_alert_active():
            self._sc_death_alert_until = 0.0
            self._sc_had_death_alert = False
            self.update_button_leds(force=True)
            self.request_render(force_full=False)
            return

        if self.is_sc_incapacitated_active():
            self._handle_sc_incap_key(key_index)
            return

        page = self.profile.pages[self.current_page_index]
        if 0 <= key_index < len(page.keys):
            kcfg = page.keys[key_index]
            self.log_event(f"Triggered Key {key_index} ({kcfg.title}) -> {kcfg.action_type}:{kcfg.param}")
            self._execute_button_or_key_action(kcfg.action_type, kcfg.param)
            self.update_button_leds()
            self.request_render()

    def is_obs_stream_confirm_pending(self, now: Optional[float] = None) -> bool:
        """Return True if the 'Are you sure?' double-tap confirmation window for OBS Stream is active."""
        if self._obs_stream_confirm_armed_at <= 0.0:
            return False
        ts = time.monotonic() if now is None else now
        if (ts - self._obs_stream_confirm_armed_at) > self._obs_stream_confirm_timeout:
            self._obs_stream_confirm_armed_at = 0.0
            return False
        return True

    def _execute_button_or_key_action(
        self, action_type: str, param: str, now: Optional[float] = None
    ) -> None:
        at = action_type.strip().lower()
        if at != "obs_stream" and self._obs_stream_confirm_armed_at > 0.0:
            self._obs_stream_confirm_armed_at = 0.0

        if at == "page":
            p_clean = param.strip().lower()
            if p_clean in ("next", "cycle", "+1"):
                target_pg = (self.current_page_index + 1) % len(self.profile.pages)
                self.current_page_index = target_pg
                if self.on_page_changed:
                    self.on_page_changed(target_pg)
            elif p_clean in ("prev", "previous", "-1"):
                target_pg = (self.current_page_index - 1) % len(self.profile.pages)
                self.current_page_index = target_pg
                if self.on_page_changed:
                    self.on_page_changed(target_pg)
            else:
                try:
                    target_pg = int(param)
                    if 0 <= target_pg < len(self.profile.pages):
                        self.current_page_index = target_pg
                        if self.on_page_changed:
                            self.on_page_changed(target_pg)
                except ValueError:
                    pass
        elif at == "page_cycle":
            step_dir = -1 if param.strip().lower() in ("prev", "previous", "-1") else 1
            target_pg = (self.current_page_index + step_dir) % len(self.profile.pages)
            self.current_page_index = target_pg
            if self.on_page_changed:
                self.on_page_changed(target_pg)
        elif at == "obs_scene":
            self.obs.set_scene(param)
        elif at == "obs_record":
            self.obs.toggle_record()
        elif at == "obs_stream":
            ts = time.monotonic() if now is None else now
            if self.is_obs_stream_confirm_pending(ts):
                elapsed = ts - self._obs_stream_confirm_armed_at
                if elapsed >= 0.08:
                    self._obs_stream_confirm_armed_at = 0.0
                    if self.profile.haptics_enabled and self.driver.connected:
                        self.driver.vibrate(HAPTIC_MEDIUM)
                    action_desc = "Cutting Live Stream" if self.obs.streaming else "Going Live"
                    self.log_event(f"Confirmed OBS Stream toggle -> {action_desc}")
                    self.obs.toggle_stream()
            else:
                self._obs_stream_confirm_armed_at = ts
                if self.profile.haptics_enabled and self.driver.connected:
                    self.driver.vibrate(HAPTIC_MEDIUM)
                prompt_desc = "CUT LIVE" if self.obs.streaming else "GO LIVE"
                self.log_event(
                    f"Are you sure you want to {prompt_desc}? Tap Button 6 again within 3.5s to confirm."
                )
        elif at == "obs_launch":
            self.obs.launch_obs()
        elif at == "stream_viewers":
            p_clean = param.strip()
            if p_clean and p_clean.lower() not in ("twitch", "auto") and not self.profile.twitch_channel:
                self.twitch.set_auto_channel(p_clean)
            tv = self.twitch.state
            if tv.configured:
                self.twitch.request_refresh(force=True)
                if tv.live:
                    self.log_event(
                        f"Twitch Viewers ({tv.channel}): {tv.viewer_count:,} live (peak {tv.peak_viewers:,})"
                    )
                elif tv.last_error:
                    self.log_event(
                        f"Refreshing Twitch viewers for {tv.channel} (last: {tv.last_error})..."
                    )
                else:
                    self.log_event(f"Refreshing Twitch viewer count for {tv.channel}...")
            else:
                self.log_event(
                    "Twitch API not configured — open Twitch Viewers settings in Control Center to enter Client ID & Secret."
                )
        elif at == "audio_mute":
            target = param or "default_sink"
            if self.audio.resolve_target(target) is None and self.audio.is_easyeffects_target(target):
                self.log_event(f"Audio target '{target}' is IDLE -> launching EasyEffects")
                self.audio.launch_easyeffects()
            else:
                self.audio.toggle_mute(target)
        elif at == "audio_default_sink":
            if self.audio.resolve_target(param) is None and self.audio.is_easyeffects_target(param):
                self.log_event(f"Output sink '{param}' is IDLE -> launching EasyEffects")
                self.audio.launch_easyeffects(set_default_sink_when_ready=True)
            else:
                self.audio.set_default_sink(param)
        elif at == "media":
            self.media.media_command(param or "PlayPause")
        elif at == "keybind":
            self.media.send_keybind_async(param)
            if (
                self.current_page_index == self.find_star_citizen_page_index()
                and param.strip().upper() == "F1"
            ):
                self._notify_starstream_action({"action": "mobiglas_opened"})
            if self._sc_active_prompt is not None:
                p_clean = param.strip()
                if p_clean in ("LBracket", "["):
                    self.log_event("Accepted Star Citizen prompt via LinuxDeck [")
                    self._notify_starstream_action({"action": "prompt_response", "response": "accepted"})
                    self.clear_sc_prompt_alert(restore_page=True)
                elif p_clean in ("RBracket", "]"):
                    self.log_event("Declined Star Citizen prompt via LinuxDeck ]")
                    self._notify_starstream_action({"action": "prompt_response", "response": "declined"})
                    self.clear_sc_prompt_alert(restore_page=True)
        elif at in ("starstream", "starstream_action"):
            self.trigger_starstream_action(param)
        elif at == "sc_action":
            p_clean = param.strip()
            if p_clean in ("toggle_mode", "toggle_hosas", "toggle_ship_lock", "clear_incapacitated"):
                self.trigger_starstream_action(p_clean)
            else:
                self._trigger_sc5_action_async(p_clean)
        elif at == "sc_toggle":
            info = eval_sc_toggle(self.sc_telemetry.snapshot, param)
            if info["available"] and info["action_name"]:
                self._trigger_sc5_action_async(info["action_name"])
            else:
                self.log_event(f"SC 5.0 Toggle '{param}' unavailable ({info['state_text']})")
        elif at == "sc_gauge":
            gid = param.strip().lower()
            if gid == "g_meter":
                self._trigger_sc5_action_async("v_ifcs_reset_gmeter_max")
            elif gid == "game_status":
                snap = self.sc_telemetry.snapshot
                self.log_event(
                    f"SC 5.0 Status -> {snap.connection_state} / {snap.game_state} "
                    f"(shard: {snap.shard_name or 'none'}, actions: {len(snap.triggerable_actions)})"
                )
        elif at == "sc_annunciator":
            info = eval_sc_annunciator(self.sc_telemetry.snapshot, param)
            self.log_event(f"SC 5.0 Annunciator ({info['title']}) -> {info['state_text']}")
        elif at == "command":
            self.media.run_command_async(param)
        elif at == "brightness_delta":
            try:
                delta = int(param)
                self.profile.brightness = max(1, min(10, self.profile.brightness + delta))
                self.driver.set_brightness(self.profile.brightness)
            except ValueError:
                pass

    # -------------------------------------------------------------------------
    # Dirty-Tile Rendering & Hardware Sync
    # -------------------------------------------------------------------------

    def _build_key_tile_image(self, key_index: int, kcfg: KeyConfig) -> Image.Image:
        pressed = key_index in self._pressed_keys
        at = kcfg.action_type.lower()
        now = time.monotonic()

        is_live_or_rec = (
            self.obs.streaming
            or self.obs.recording
            or self.obs.starting_stream
            or self.obs.starting_record
        )
        pulse = 0.5 * (1.0 - math.cos(now * 2.0 * math.pi / 1.6))
        passive_glow = blend_rgb((18, 1, 3), (95, 8, 14), pulse) if is_live_or_rec else None

        if self.is_sc_death_alert_active(now):
            remaining = max(0.0, self._sc_death_alert_until - now)
            progress = max(0.0, min(1.0, remaining / 5.5))
            phase = int(now * 5.0) % 2
            step = int(now * 12.0)
            ecg_spark = [
                95.0 if ((i + step) % 12 == 0) else (10.0 if ((i + step) % 12 == 1) else 26.0)
                for i in range(16)
            ]
            is_vessel = "VESSEL" in self._sc_death_title.upper() or bool(self._sc_death_vehicle)
            vehicle_label = self._sc_death_vehicle or ("VESSEL" if is_vessel else "SIGNAL")
            d_title = self._sc_death_title or ("VESSEL DESTROYED" if is_vessel else "K.I.A. FLATLINE")
            d_sub = self._sc_death_subtitle or "SIGNAL LOST"

            kia_tiles = [
                ("ALERT", "CRITICAL", "warning", "#FF1744" if phase == 0 else "#FF9100", False, "WARN", None, None),
                (d_title, d_sub, "skull", "#FF1744", phase == 0, "DEAD", None, None),
                (vehicle_label, "DESTROYED" if is_vessel else "LOST", "ship" if is_vessel else "flatline", "#FF1744", phase == 1, "0 BPM", None, None),
                ("ALERT", "CRITICAL", "warning", "#FF1744" if phase == 1 else "#FF9100", False, "WARN", None, None),
                ("BIOMETRIC", "FLATLINE", "flatline", "#FF1744", False, "ECG", ecg_spark, None),
                ("HULL" if is_vessel else "TRAUMA", "BREACH" if is_vessel else "LETHAL", "ship" if is_vessel else "skull", "#FF1744", False, "LOSS", ecg_spark, None),
                ("IMPRINT", "SYNCING", "mobiglas", "#FF5252", False, "MED", ecg_spark, None),
                ("REGEN", f"{remaining:.1f}s", "visor", "#00E5FF", False, "SYNC", None, 1.0 - progress),
                ("TAP ANY", "DISMISS", "close", "#FF5252", phase == 1, "ACK", None, None),
                ("MEDBAY", "EN ROUTE", "shield", "#FF1744", False, "TIER 1", None, None),
                ("CORPSE", "MARKER", "starmap", "#FF9100", False, "BEACON", None, None),
                ("TAP ANY", "DISMISS", "close", "#FF5252", phase == 0, "ACK", None, None),
            ]
            t_title, t_sub, t_icon, t_acc, t_press, t_badge, t_spark, t_prog = kia_tiles[key_index % 12]
            if is_tile_text_overflowing(t_title, t_sub):
                self._has_overflowing_text = True
            return render_key_tile(
                title=t_title,
                subtitle=t_sub,
                icon=t_icon,
                accent_color=t_acc,
                active=True,
                pressed=pressed or t_press,
                sparkline=t_spark,
                badge=t_badge,
                progress=t_prog,
                ticker_offset=now,
            )

        if self.is_sc_incapacitated_active(now):
            if self._sc_incap_since_wall > 0.0:
                downed_sec = max(0, int(time.time() - self._sc_incap_since_wall))
            else:
                downed_sec = max(0, int(now - self._sc_incap_started_mono))
            mm, ss = divmod(downed_sec, 60)
            timer_str = f"{mm:02d}:{ss:02d}"

            phase = int(now * 3.2) % 2
            step = int(now * 7.0)
            ecg_spark = [
                82.0 if ((i + step) % 14 == 0) else (14.0 if ((i + step) % 14 == 1) else 28.0)
                for i in range(16)
            ]

            sending_beacon = now < self._sc_incap_beacon_sending_until
            if sending_beacon:
                b_prog = 1.0 - max(0.0, min(1.0, (self._sc_incap_beacon_sending_until - now) / 2.15))
                beacon_action = ("SENDING...", "HOLDING M", "medcross", "#00E5FF", True, "TX", None, b_prog)
            elif self._sc_incap_beacon:
                beacon_action = ("RESEND M", "BEACON ON", "medcross", "#00FF66", False, "HOLD M", None, None)
            else:
                beacon_action = (
                    "CALL BEACON",
                    "HOLD M (2s)",
                    "medcross",
                    "#00FF66" if phase == 0 else "#00E5FF",
                    phase == 0,
                    "HOLD M",
                    None,
                    None,
                )

            regenerating = now < self._sc_incap_regenerating_until
            regen_confirm = self.is_sc_incap_regen_confirm_pending(now)
            if regenerating:
                r_prog = 1.0 - max(0.0, min(1.0, (self._sc_incap_regenerating_until - now) / 2.35))
                regen_action = ("IMPRINTING", "HOLD BKSP", "skull", "#00E5FF", True, "SYNC", None, r_prog)
            elif regen_confirm:
                c_rem = max(
                    0.0,
                    self._sc_incap_regen_confirm_timeout - (now - self._sc_incap_regen_confirm_armed_at),
                )
                c_prog = max(0.0, min(1.0, c_rem / self._sc_incap_regen_confirm_timeout))
                regen_action = (
                    "TAP AGAIN",
                    "CONFIRM KIA",
                    "warning",
                    "#FFB300" if phase == 0 else "#FF1744",
                    phase == 0,
                    "SURE?",
                    None,
                    c_prog,
                )
            else:
                regen_action = ("REGENERATE", "HOLD BKSP", "skull", "#FF1744", False, "2-TAP", None, None)

            if self._sc_active_prompt is not None:
                mid_top = ("ACCEPT [", "PARTY / OP", "check", "#00FF66" if phase == 0 else "#6EE7B7", phase == 0, "ACCEPT", None, None)
                mid_bot = ("DECLINE ]", "REJECT", "close", "#FF1744" if phase == 1 else "#FF5252", phase == 1, "NO", None, None)
            else:
                mid_top = ("ACCEPT [", "PARTY INV", "check", "#00E5FF", False, "[", None, None)
                mid_bot = ("CHAT HUD", "MEDIC COMMS", "discord", "#7289DA", False, "F12", None, None)

            beacon_status = (
                ("BEACON", "EN ROUTE", "comms", "#00FF66", False, "ACTIVE", None, None)
                if self._sc_incap_beacon
                else ("BEACON", "NONE SENT", "comms", "#FF9100" if phase == 1 else "#FF5252", False, "NO TX", None, None)
            )
            dismiss_action = ("DISMISS", "CLEAR ALERT", "close", "#FF9100", False, "ACK", None, None)

            incap_tiles = [
                ("INCAP", "DOWNED", "warning", "#FF1744" if phase == 0 else "#FF9100", phase == 0, "ALERT", None, None),
                ("BLEEDOUT", timer_str, "flatline", "#FF1744", False, "DOWN", None, None),
                beacon_status,
                ("VITALS", "CRITICAL", "flatline", "#FF1744" if phase == 1 else "#FF9100", False, "ECG", ecg_spark, None),
                beacon_action,
                mid_top,
                regen_action,
                dismiss_action,
                beacon_action,
                mid_bot,
                regen_action,
                dismiss_action,
            ]
            t_title, t_sub, t_icon, t_acc, t_press, t_badge, t_spark, t_prog = incap_tiles[key_index % 12]
            if is_tile_text_overflowing(t_title, t_sub):
                self._has_overflowing_text = True
            return render_key_tile(
                title=t_title,
                subtitle=t_sub,
                icon=t_icon,
                accent_color=t_acc,
                active=True,
                pressed=pressed or t_press,
                sparkline=t_spark,
                badge=t_badge,
                progress=t_prog,
                ticker_offset=now,
            )

        if self.is_shift_overlay_visible(now):
            if key_index == 0:
                t_title, t_sub, t_icon, t_acc, t_act, t_badge = (
                    "SHIFT LAYER",
                    "HOLD 0 + 1-7",
                    "shift",
                    "#00E5FF",
                    True,
                    "FN",
                )
            elif key_index == 1:
                cur_pg = self.profile.pages[self.current_page_index]
                t_title, t_sub, t_icon, t_acc, t_act, t_badge = (
                    cur_pg.name,
                    f"PAGE {self.current_page_index + 1}/{len(self.profile.pages)}",
                    "mobiglas",
                    cur_pg.accent_color,
                    False,
                    "NOW",
                )
            elif key_index == 2:
                snap = self.sc_telemetry.snapshot
                t_title, t_sub, t_icon, t_acc, t_act, t_badge = (
                    "SC 5.0",
                    snap.connection_state,
                    "ship",
                    "#00FF66" if snap.is_live else "#607D8B",
                    snap.is_live,
                    "SC5",
                )
            elif key_index == 3:
                t_title, t_sub, t_icon, t_acc, t_act, t_badge = (
                    "Quick Tap 0",
                    "NEXT PAGE",
                    "next",
                    "#00FF66",
                    False,
                    "TAP",
                )
            elif key_index == 4:
                t_title, t_sub, t_icon, t_acc, t_act, t_badge = (
                    "MODIFIER (0)",
                    "HELD",
                    "shift",
                    "#00E5FF",
                    True,
                    "BTN 0",
                )
            else:
                s_idx = key_index - 4
                scfg = (
                    self.profile.shift_buttons[s_idx]
                    if s_idx < len(self.profile.shift_buttons)
                    else ButtonConfig(f"Shift {s_idx}", "#607D8B", "none", "")
                )
                sat = scfg.action_type.lower()
                sp = scfg.param.strip().lower()
                t_icon = "default"
                t_sub = sat.upper()
                t_act = False
                if sat == "page":
                    t_icon = "mobiglas"
                    try:
                        p_num = int(scfg.param)
                        t_act = p_num == self.current_page_index
                        pg_name = self.profile.pages[p_num].name if 0 <= p_num < len(self.profile.pages) else f"PAGE {p_num + 1}"
                        t_sub = f"PAGE {p_num + 1}" if pg_name.lower() == scfg.label.strip().lower() else pg_name
                    except ValueError:
                        t_sub = scfg.param.upper()
                elif sat == "audio_mute":
                    ep = self.audio.resolve_target(scfg.param or "default_sink")
                    t_icon = "mic_mute" if (ep and ep.muted) else "mic"
                    t_act = bool(ep and ep.muted)
                    t_sub = "MUTED" if t_act else "LIVE"
                elif sat == "media":
                    t_icon = "play_pause"
                    t_act = self.media.playing
                    t_sub = "PLAYING" if t_act else scfg.param.upper()
                elif sat == "command":
                    t_icon = "camera" if "spectacle" in sp else "terminal"
                    t_sub = "RUN"
                t_title = scfg.label
                t_acc = scfg.color
                t_badge = f"0+{s_idx}"

            if is_tile_text_overflowing(t_title, t_sub):
                self._has_overflowing_text = True
            return render_key_tile(
                title=t_title,
                subtitle=t_sub,
                icon=t_icon,
                accent_color=t_acc,
                active=t_act,
                pressed=pressed,
                badge=t_badge,
                ticker_offset=now,
            )

        if self._sc_active_prompt is not None:
            pulse_on = (int(now * 4.5) % 2) == 0
            p_kind = str(self._sc_active_prompt.get("kind") or "").lower()
            p_title = str(self._sc_active_prompt.get("title") or "INCOMING PROMPT").upper()
            p_sub = str(self._sc_active_prompt.get("subtitle") or "AWAITING RESPONSE").upper()
            p_sender = str(self._sc_active_prompt.get("sender") or "").upper()
            p_amount = str(self._sc_active_prompt.get("amount") or "").upper()

            is_wallet = (
                "TRANSFER" in p_title
                or "PAYMENT" in p_title
                or "WALLET" in p_title
                or "transfer" in p_kind
                or "wallet" in p_kind
                or bool(p_amount)
            )
            is_mission = (
                "MISSION" in p_title
                or "CONTRACT" in p_title
                or "contract" in p_kind
                or "mission" in p_kind
            )
            is_party = "PARTY" in p_title or "party" in p_kind or "SQUAD" in p_title
            is_friend = "FRIEND" in p_title or "friend" in p_kind

            if at == "keybind" and kcfg.param.strip() in ("LBracket", "["):
                if is_wallet:
                    sub_txt = f"{p_amount} aUEC" if p_amount else "ACCEPT aUEC"
                    badge_txt = "aUEC"
                    acc = "#00FF66" if pulse_on else "#FFB300"
                elif is_mission:
                    sub_txt = "ACCEPT OP"
                    badge_txt = "MISSION"
                    acc = "#00FF66" if pulse_on else "#00E5FF"
                elif is_party:
                    sub_txt = "JOIN SQUAD"
                    badge_txt = "PARTY"
                    acc = "#00FF66" if pulse_on else "#6EE7B7"
                elif is_friend:
                    sub_txt = "ADD FRIEND"
                    badge_txt = "FRIEND"
                    acc = "#00FF66" if pulse_on else "#B388FF"
                else:
                    sub_txt = ">>> TAP [ <<<"
                    badge_txt = "ACCEPT"
                    acc = "#00FF66" if pulse_on else "#6EE7B7"

                if is_tile_text_overflowing("ACCEPT [", sub_txt):
                    self._has_overflowing_text = True
                return render_key_tile(
                    title="ACCEPT [",
                    subtitle=sub_txt,
                    icon="check",
                    accent_color=acc,
                    active=True,
                    pressed=pressed or pulse_on,
                    badge=badge_txt,
                    ticker_offset=now,
                )

            if at == "keybind" and kcfg.param.strip() in ("RBracket", "]"):
                if is_wallet:
                    sub_txt = "DECLINE"
                    badge_txt = "REJECT"
                elif is_mission:
                    sub_txt = "DECLINE OP"
                    badge_txt = "PASS"
                elif is_party:
                    sub_txt = "DECLINE"
                    badge_txt = (p_sender[:8] if p_sender else "NO")
                else:
                    sub_txt = ">>> TAP ] <<<"
                    badge_txt = (p_sender[:8] if p_sender else "DECLINE")

                if is_tile_text_overflowing("DECLINE ]", sub_txt):
                    self._has_overflowing_text = True
                return render_key_tile(
                    title="DECLINE ]",
                    subtitle=sub_txt,
                    icon="close",
                    accent_color="#FF1744" if pulse_on else "#FF5252",
                    active=True,
                    pressed=pressed or (not pulse_on),
                    badge=badge_txt,
                    ticker_offset=now,
                )

            if key_index == 8 and self.current_page_index == self.find_star_citizen_page_index():
                card_icon = "wallet" if is_wallet else ("starmap" if is_mission else ("party" if is_party else "comms"))
                card_badge = "aUEC" if is_wallet else ("OP" if is_mission else ("SQUAD" if is_party else "PROMPT"))
                card_title = (p_amount + " aUEC") if (is_wallet and p_amount) else p_title
                card_sub = p_sender or p_sub
                card_color = "#FFD740" if is_wallet else ("#00E5FF" if is_mission else "#7289DA")
                if is_tile_text_overflowing(card_title, card_sub):
                    self._has_overflowing_text = True
                return render_key_tile(
                    title=card_title,
                    subtitle=card_sub,
                    icon=card_icon,
                    accent_color=card_color,
                    active=True,
                    pressed=pressed,
                    badge=card_badge,
                    ticker_offset=now,
                )

        if self.is_obs_stream_confirm_pending() and (at == "obs_stream" or key_index == 10):
            cutting = self.obs.streaming
            if cutting:
                sub_prompt = "TAP 6: CUT"
            elif not self.obs.connected:
                sub_prompt = "OPEN+GO LIVE"
            else:
                sub_prompt = "TAP 6: LIVE"
            return render_key_tile(
                title="ARE YOU SURE?",
                subtitle=sub_prompt,
                icon="close" if cutting else "stream",
                accent_color="#FF1744" if cutting else "#FFB800",
                active=True,
                pressed=pressed,
                badge="CUT LIVE?" if cutting else "GO LIVE?",
                ticker_offset=now,
            )

        subtitle = ""
        active = False
        progress: Optional[float] = None
        sparkline = None
        badge = ""
        icon = kcfg.icon
        accent = kcfg.accent_color

        if at == "obs_scene":
            active = self.obs.current_scene.lower() == kcfg.param.lower()
            if active:
                tv = self.twitch.state
                if self.profile.show_viewers_on_active_scene and tv.configured and tv.live:
                    subtitle = format_viewers_subtitle(tv.viewer_count)
                    badge = "LIVE"
                elif (
                    self.profile.show_viewers_on_active_scene
                    and tv.configured
                    and tv.last_error == "AUTH ERR"
                    and self.obs.streaming
                ):
                    subtitle = "TW AUTH"
                    badge = "ON"
                else:
                    subtitle = "ACTIVE"
                    badge = "ON"
            else:
                subtitle = "READY" if self.obs.connected else "OFFLINE"

        elif at == "stream_viewers":
            p_clean = kcfg.param.strip()
            if p_clean and p_clean.lower() not in ("twitch", "auto") and not self.profile.twitch_channel:
                self.twitch.set_auto_channel(p_clean)
            tv = self.twitch.state
            if not tv.configured:
                subtitle = "SET API"
                badge = "CFG"
            elif tv.last_error:
                subtitle = tv.last_error
                badge = "ERR"
                accent = "#FF5252"
            elif tv.live:
                active = True
                subtitle = format_viewers_subtitle(tv.viewer_count)
                if len(tv.viewer_history) >= 2 and max(tv.viewer_history) > 0:
                    peak = max(1.0, max(tv.viewer_history))
                    sparkline = [
                        max(8.0, min(100.0, (v / peak) * 95.0))
                        for v in tv.viewer_history
                    ]
                    badge = ""
                else:
                    badge = "LIVE"
            else:
                subtitle = "SYNC..." if tv.last_updated_mono == 0.0 else "OFFLINE"
                badge = "TW"

        elif at == "obs_record":
            active = self.obs.recording or self.obs.starting_record
            if self.obs.starting_record and not self.obs.recording:
                subtitle = "STARTING..."
                badge = "OPEN"
            else:
                subtitle = (self.obs.record_timecode or "REC") if self.obs.recording else "STOPPED"
                if self.obs.recording:
                    badge = "REC"

        elif at == "obs_stream":
            active = self.obs.streaming or self.obs.starting_stream
            if self.obs.starting_stream and not self.obs.streaming:
                subtitle = "STARTING..."
                badge = "OPEN"
            else:
                subtitle = (self.obs.stream_timecode or "LIVE") if self.obs.streaming else "OFFLINE"
                if self.obs.streaming:
                    badge = "LIVE"

        elif at == "obs_launch":
            active = self.obs.connected
            subtitle = "CONNECTED" if active else "LAUNCH"
            if active:
                badge = "WS"

        elif at == "audio_mute":
            target = kcfg.param or "default_sink"
            ep = self.audio.resolve_target(target)
            if ep is not None:
                if ep.muted:
                    subtitle = "MUTED"
                    badge = "MUTE"
                    accent = "#FF3355"
                    if "mic" in icon:
                        icon = "mic_mute"
                    else:
                        icon = "mute"
                else:
                    active = True
                    subtitle = f"{int(round(ep.volume * 100))}%"
                    progress = min(1.0, ep.volume)
            elif self.audio.starting_easyeffects and (
                self.audio.is_easyeffects_target(target)
                or self.audio.is_easyeffects_target(kcfg.title)
            ):
                active = True
                subtitle = "STARTING..."
                badge = "OPEN"
            else:
                subtitle = "IDLE"

        elif at == "audio_default_sink":
            ep = self.audio.resolve_target(kcfg.param)
            if ep is not None:
                active = ep.id == self.audio.default_sink
                subtitle = "ACTIVE" if active else f"{int(round(ep.volume * 100))}%"
                if active:
                    badge = "OUT"
            elif self.audio.starting_easyeffects and (
                self.audio.is_easyeffects_target(kcfg.param)
                or self.audio.is_easyeffects_target(kcfg.title)
            ):
                active = True
                subtitle = "STARTING..."
                badge = "OPEN"
            else:
                subtitle = "IDLE"

        elif at == "media":
            if kcfg.param == "PlayPause":
                active = self.media.playing
                subtitle = "PLAYING" if active else "PAUSED"
            else:
                subtitle = kcfg.param.upper()

        elif at == "telemetry":
            m = self.telemetry.metrics
            p = kcfg.param.lower()
            if p == "cpu":
                subtitle = f"{m.cpu_percent:.0f}% {m.cpu_temp_c:.0f}°C"
                sparkline = list(m.cpu_history)
            elif p == "cpu_temp":
                subtitle = f"{m.cpu_temp_c:.1f}°C"
                progress = min(1.0, m.cpu_temp_c / 95.0)
            elif p == "gpu":
                subtitle = f"{m.gpu_percent:.0f}% {m.gpu_temp_c:.0f}°C"
                sparkline = list(m.gpu_history)
            elif p == "vram":
                subtitle = f"{m.gpu_vram_used_gb:.1f}/{m.gpu_vram_total_gb:.0f}G"
                progress = m.gpu_vram_used_gb / max(1.0, m.gpu_vram_total_gb)
            elif p == "ram":
                subtitle = f"{m.ram_used_gb:.1f}G ({m.ram_percent:.0f}%)"
                sparkline = list(m.ram_history)
            elif p == "nvme_temp":
                subtitle = f"{m.nvme_temp_c:.0f}°C"
                progress = min(1.0, m.nvme_temp_c / 85.0)
            elif p == "psu_temp":
                subtitle = f"{m.psu_temp_c:.1f}°C"
                progress = min(1.0, m.psu_temp_c / 70.0)
            elif p == "battery":
                subtitle = f"{m.battery_percent:.0f}%"
                progress = min(1.0, m.battery_percent / 100.0)
            elif p == "net_down":
                subtitle = f"{m.net_down_mbps:.2f} MB/s"
                sparkline = list(m.net_history)
            elif p == "net_up":
                subtitle = f"{m.net_up_mbps:.2f} MB/s"
                sparkline = list(m.net_history)
            elif p == "clock":
                now_dt = datetime.datetime.now()
                subtitle = now_dt.strftime("%H:%M:%S")

        elif at in ("starstream", "starstream_action", "sc_action"):
            p_low = kcfg.param.lower()
            if self.sc_state:
                if "mode" in p_low:
                    subtitle = str(self.sc_state.get("mode", "SOLO")).upper()
                    active = subtitle == "ORG OP"
                    badge = "MODE"
                elif "hosas" in p_low:
                    sh = bool(self.sc_state.get("show_hosas"))
                    subtitle = "SHOWN" if sh else "HIDDEN"
                    active = sh
                    badge = "HOSAS"
                elif "ship_lock" in p_low:
                    sl = bool(self.sc_state.get("ship_locked"))
                    subtitle = "LOCKED" if sl else "UNLOCKED"
                    active = sl
                    badge = "SHIP"
                elif "objective_lock" in p_low:
                    ol = bool(self.sc_state.get("objective_locked"))
                    subtitle = "LOCKED" if ol else "UNLOCKED"
                    active = ol
                    badge = "OBJ"
                else:
                    subtitle = "STARSTREAM"
                    badge = "SC"
            else:
                subtitle = "STANDBY"
                badge = "SC"

        elif at == "brightness_delta":
            subtitle = f"{self.profile.brightness * 10}%"
            progress = self.profile.brightness / 10.0

        elif at == "keybind":
            subtitle = format_keybind_badge(kcfg.param)
            badge = "KEY"
            if self.current_page_index == self.find_star_citizen_page_index():
                if kcfg.param.strip().upper() == "F1" or kcfg.icon.lower() == "mobiglas":
                    w_auec = int(self.sc_state.get("wallet_auec", 0) or 0) if self.sc_state else 0
                    subtitle = f"{w_auec:,} aUEC"
                    badge = "F1" if self.sc_state else "KEY"
                    if w_auec > 0:
                        active = True

        elif at == "page_cycle":
            subtitle = "NEXT PG"
            badge = "PG"

        elif at == "sc_gauge":
            snap = self.sc_telemetry.snapshot
            info = eval_sc_gauge(snap, kcfg.param)
            title_override = kcfg.title if kcfg.title and kcfg.title != "Key" else info["title"]
            subtitle = str(info["value"])
            badge = str(info["subtitle"])[:8]
            accent = "#FF2244" if (snap.is_live and snap.is_dead) else str(info["accent"])
            active = bool(info["active"])
            progress = float(info["fill_ratio"]) if snap.is_live else None

        elif at == "sc_toggle":
            snap = self.sc_telemetry.snapshot
            info = eval_sc_toggle(snap, kcfg.param)
            title_override = kcfg.title if kcfg.title and kcfg.title != "Key" else info["title"]
            subtitle = str(info["state_text"])
            badge = "SC5" if snap.is_live else "OFF"
            accent = "#FF2244" if (snap.is_live and snap.is_dead) else str(info["accent"])
            active = bool(info["active"])

        elif at == "sc_annunciator":
            snap = self.sc_telemetry.snapshot
            info = eval_sc_annunciator(snap, kcfg.param)
            title_override = info["title"]
            subtitle = str(info["state_text"])
            badge = "WARN" if info["severity"] in ("minor", "major") else "LAMP"
            flashing_on = (not info["flashing"]) or ((int(now * 4.0) % 2) == 0)
            accent = str(info["accent"]) if flashing_on else "#3A1018"
            active = info["severity"] in ("minor", "major") and flashing_on

        elif at == "sc_action":
            snap = self.sc_telemetry.snapshot
            raw_act = kcfg.param.strip()
            has_hold = ":" in raw_act
            if not snap.is_live:
                subtitle = "STALE" if snap.is_stale else "OFFLINE"
                accent = "#5A6577"
                badge = "SC5"
            else:
                subtitle = "HOLD" if has_hold else "READY"
                badge = "SC5"
                if snap.is_dead:
                    accent = "#FF2244"

        elif at == "command":
            if self.audio.is_easyeffects_target(kcfg.param) or self.audio.is_easyeffects_target(kcfg.title):
                if self.audio.is_easyeffects_running():
                    active = True
                    subtitle = "ACTIVE"
                    badge = "ON"
                elif self.audio.starting_easyeffects:
                    active = True
                    subtitle = "STARTING..."
                    badge = "OPEN"
                else:
                    subtitle = "IDLE"
            elif self.sc_state and self.current_page_index == self.find_star_citizen_page_index() and kcfg.icon == "ship":
                active = True
                sc_ship = str(self.sc_state.get("ship") or "STANDBY")
                sc_qstate = str(self.sc_state.get("quantum_state") or "FLIGHT")
                subtitle = sc_qstate
                title_override = sc_ship
                badge = "PILOT" if self.sc_state.get("ship_owner") == self.sc_state.get("player_handle") else "CREW"
            else:
                subtitle = "RUN"

        t_title = title_override if "title_override" in locals() else kcfg.title
        t_dots = palette_dots_val if "palette_dots_val" in locals() else None
        if is_tile_text_overflowing(t_title, subtitle):
            self._has_overflowing_text = True
        return render_key_tile(
            title=t_title,
            subtitle=subtitle,
            icon=icon,
            accent_color=accent,
            active=active,
            pressed=pressed,
            progress=progress,
            sparkline=sparkline,
            badge=badge,
            passive_glow=passive_glow,
            ticker_offset=now,
            palette_dots=t_dots,
        )

    def _build_strip_slot_image(self, slot_index: int, dcfg: DialConfig) -> Image.Image:
        now = time.monotonic()
        if self.is_sc_death_alert_active(now):
            remaining = max(0.0, self._sc_death_alert_until - now)
            progress = max(0.0, min(1.0, remaining / 5.5))
            emergency_strips = [
                ("HULL", "0%", 0.0, True, "#FF1744"),
                ("SIGNAL", "LOST", 0.0, True, "#FF1744"),
                ("BIO", "0 BPM", 0.0, True, "#FF1744"),
                ("IMPRINT", "SYNC", 0.85, False, "#FF5252"),
                ("MEDBAY", "TIER 1", 0.60, False, "#FF9100"),
                ("REGEN", f"{remaining:.1f}s", 1.0 - progress, False, "#00E5FF"),
            ]
            s_lbl, s_val, s_lvl, s_mute, s_acc = emergency_strips[slot_index % 6]
            return render_strip_slot(
                label=s_lbl,
                value_text=s_val,
                level=s_lvl,
                muted=s_mute,
                accent_color=s_acc,
                ticker_offset=now,
            )

        is_live_or_rec = (
            self.obs.streaming
            or self.obs.recording
            or self.obs.starting_stream
            or self.obs.starting_record
        )
        if self.is_sc_incapacitated_active(now):
            incap_pulse = 0.5 * (1.0 - math.cos(now * 2.0 * math.pi / 0.75))
            passive_glow = blend_rgb((32, 2, 4), (150, 22, 10), incap_pulse)
        else:
            pulse = 0.5 * (1.0 - math.cos(now * 2.0 * math.pi / 1.6))
            passive_glow = blend_rgb((18, 1, 3), (95, 8, 14), pulse) if is_live_or_rec else None

        at = dcfg.action_type.lower()
        if is_strip_text_overflowing(dcfg.label):
            self._has_overflowing_text = True
        if at == "audio":
            ep = self.audio.resolve_target(dcfg.param)
            if ep is not None:
                return render_strip_slot(
                    label=dcfg.label,
                    value_text=f"{int(round(ep.volume * 100))}%",
                    level=min(1.0, ep.volume),
                    muted=ep.muted,
                    accent_color=dcfg.accent_color,
                    passive_glow=passive_glow,
                    ticker_offset=now,
                )
            idle_label = (
                "START..."
                if self.audio.starting_easyeffects
                and (
                    self.audio.is_easyeffects_target(dcfg.param)
                    or self.audio.is_easyeffects_target(dcfg.label)
                )
                else "IDLE"
            )
            return render_strip_slot(
                label=dcfg.label,
                value_text=idle_label,
                level=0.0,
                muted=False,
                accent_color=dcfg.accent_color,
                passive_glow=passive_glow,
                ticker_offset=now,
            )

        if at == "sc_dial":
            snap = self.sc_telemetry.snapshot
            mode = (dcfg.param or "flight").strip().lower()
            if mode == "speed_limiter":
                info = eval_sc_toggle(snap, "speed_limiter")
                return render_strip_slot(
                    label=dcfg.label or "SPD LIM",
                    value_text=info["state_text"],
                    level=1.0 if info["active"] else 0.25,
                    muted=not snap.is_live,
                    accent_color=info["accent"],
                    passive_glow=passive_glow,
                    ticker_offset=now,
                )
            if mode == "operator_mode":
                info = eval_sc_toggle(snap, "operator_mode")
                return render_strip_slot(
                    label=dcfg.label or "OP MODE",
                    value_text=info["state_text"],
                    level=1.0 if info["active"] else 0.0,
                    muted=not snap.is_live,
                    accent_color=info["accent"],
                    passive_glow=passive_glow,
                    ticker_offset=now,
                )
            if mode == "scan_focus":
                return render_strip_slot(
                    label=dcfg.label or "SCAN",
                    value_text="LIVE" if snap.is_live else "OFF",
                    level=0.75 if snap.is_live else 0.0,
                    muted=not snap.is_live,
                    accent_color="#00E5FF" if snap.is_live else "#5A6577",
                    passive_glow=passive_glow,
                    ticker_offset=now,
                )
            tabs = SC_DIAL_MODES.get(mode, ("SC", ["speed"]))[1]
            tab_idx = self._sc_dial_tabs.get(slot_index, 0) % max(1, len(tabs))
            gid = tabs[tab_idx] if tabs else "speed"
            info = eval_sc_gauge(snap, gid)
            return render_strip_slot(
                label=str(info["title"]).upper()[:8],
                value_text=str(info["value"])[:8],
                level=float(info["fill_ratio"]),
                muted=not snap.is_live,
                accent_color=str(info["accent"]),
                passive_glow=passive_glow,
                ticker_offset=now,
            )

        if at == "brightness":
            lv = 0.0 if self.screen_sleeping else (self.profile.brightness / 10.0)
            return render_strip_slot(
                label=dcfg.label,
                value_text="OFF" if self.screen_sleeping else f"{self.profile.brightness * 10}%",
                level=lv,
                muted=self.screen_sleeping,
                accent_color=dcfg.accent_color,
                passive_glow=passive_glow,
                ticker_offset=now,
            )

        return render_strip_slot(
            label=dcfg.label,
            value_text=f"P{self.current_page_index + 1}",
            level=(self.current_page_index + 1) / max(1, len(self.profile.pages)),
            muted=False,
            accent_color=dcfg.accent_color,
            passive_glow=passive_glow,
            ticker_offset=now,
        )

    def render_all(self, push_to_hardware: bool = True, force_full: bool = False) -> None:
        """Render tiles and push ONLY dirty (changed) tiles or regions to hardware."""
        with self._render_lock:
            self._has_overflowing_text = False
            canvas = Image.new("RGB", (480, 270), (8, 10, 14))
            dirty_strips: list[tuple[int, Image.Image]] = []
            dirty_keys: list[tuple[int, Image.Image]] = []

            for i, dcfg in enumerate(self.profile.dials[:6]):
                s_img = self._build_strip_slot_image(i, dcfg)
                self.last_strip_images[i] = s_img
                sx = 0 if i < 3 else 420
                sy = (i % 3) * 90
                canvas.paste(s_img, (sx, sy))
                s_bytes = s_img.tobytes()
                if force_full or s_bytes != self._sent_strip_bytes[i]:
                    self._sent_strip_bytes[i] = s_bytes
                    dirty_strips.append((i, s_img))

            page = self.profile.pages[self.current_page_index]
            for k, kcfg in enumerate(page.keys[:12]):
                k_img = self._build_key_tile_image(k, kcfg)
                self.last_key_images[k] = k_img
                kx = 60 + (k % 4) * 90
                ky = (k // 4) * 90
                canvas.paste(k_img, (kx, ky))
                k_bytes = k_img.tobytes()
                if force_full or k_bytes != self._sent_key_bytes[k]:
                    self._sent_key_bytes[k] = k_bytes
                    dirty_keys.append((k, k_img))

            self.last_screen_image = canvas

            if push_to_hardware and self.driver.connected and not self.screen_sleeping:
                if force_full:
                    self.driver.draw_image(0, 0, canvas, refresh=True)
                elif len(dirty_keys) >= 6 and not dirty_strips:
                    center_crop = canvas.crop((60, 0, 420, 270))
                    self.driver.draw_image(60, 0, center_crop, refresh=True)
                elif dirty_strips or dirty_keys:
                    for s_idx, s_img in dirty_strips:
                        self.driver.draw_strip_slot(s_idx, s_img, refresh=False)
                    for k_idx, k_img in dirty_keys:
                        self.driver.draw_key(k_idx, k_img, refresh=False)
                    self.driver.refresh_display()

            if self.on_screen_updated and (force_full or dirty_strips or dirty_keys):
                try:
                    self.on_screen_updated(canvas.copy())
                except Exception:
                    pass

    def update_button_leds(self, force: bool = False, now: Optional[float] = None) -> None:
        """Update the 8 bottom RGB physical button colors, sending only changed LEDs over USB."""
        ts = time.monotonic() if now is None else now
        # Smooth 1.6-second breathing cycle between deep ember red and bright crimson red
        pulse = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 1.6))
        pulse_red = blend_rgb((35, 0, 4), (255, 10, 20), pulse)
        passive_red = blend_rgb((18, 1, 3), (95, 8, 14), pulse)
        confirm_pending = self.is_obs_stream_confirm_pending(ts)
        death_active = self.is_sc_death_alert_active(ts)
        incap_active = self.is_sc_incapacitated_active(ts)
        prompt_active = self._sc_active_prompt is not None
        is_live_or_rec = (
            self.obs.streaming
            or self.obs.recording
            or self.obs.starting_stream
            or self.obs.starting_record
        )

        shift_active = self._btn0_held and bool(self.profile.shift_buttons)
        shift_pulse = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.55))
        active_buttons = self.profile.shift_buttons[:8] if shift_active else self.profile.buttons[:8]

        for idx, bcfg in enumerate(active_buttons):
            base_rgb = hex_to_rgb(bcfg.color)
            is_black = (max(base_rgb) < 18) or (
                bcfg.color.strip().lower() in ("#000000", "#000", "black", "off")
            )
            at = bcfg.action_type.lower()

            if death_active:
                # Alternating 3Hz crimson hazard flash across all 8 physical RGB buttons
                flash = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.32 + (idx % 2) * math.pi))
                rgb = blend_rgb((30, 0, 4), (255, 12, 24), flash)
            elif prompt_active and idx in (3, 4):
                # Pulse physical buttons 3 & 4 in emerald green (Accept [) and crimson (Decline ])
                p_flash = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.45))
                if idx == 3:
                    rgb = blend_rgb((0, 45, 18), (0, 255, 102), p_flash)
                else:
                    rgb = blend_rgb((45, 0, 10), (255, 25, 55), 1.0 - p_flash)
            elif confirm_pending and at == "obs_stream":
                flash = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.25))
                rgb = blend_rgb((255, 10, 20), (255, 185, 0), flash)
            elif incap_active:
                # Persistent alternating crimson-amber trauma pulse matching VKB Gladiator EVO sticks
                flash = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.55 + (idx % 2) * math.pi))
                rgb = blend_rgb((255, 8, 18), (255, 115, 0), flash)
            elif shift_active and idx == 0:
                # Pulse Circle (Button 0) bright cyan-white while Shift Modifier is held
                rgb = blend_rgb((0, 185, 255), (255, 255, 255), shift_pulse)
            elif is_black:
                if is_live_or_rec:
                    rgb = passive_red
                else:
                    rgb = (0, 0, 0)
            elif idx == 0 or at == "page_cycle":
                rgb = base_rgb
            elif at == "page":
                try:
                    target_page = int(bcfg.param)
                except ValueError:
                    target_page = -1
                if target_page == self.current_page_index:
                    rgb = base_rgb
                else:
                    dimmed = blend_rgb((0, 0, 0), base_rgb, 0.45 if shift_active else 0.22)
                    rgb = blend_rgb(dimmed, (60, 4, 8), pulse * 0.4) if is_live_or_rec else dimmed
            elif at == "audio_mute":
                ep = self.audio.resolve_target(bcfg.param or "default_sink")
                if ep and ep.muted:
                    rgb = (255, 25, 45)
                else:
                    rgb = base_rgb
            elif at == "obs_record":
                if self.obs.recording or self.obs.starting_record:
                    rgb = pulse_red
                else:
                    dimmed = blend_rgb((0, 0, 0), base_rgb, 0.28)
                    rgb = blend_rgb(dimmed, (60, 4, 8), pulse * 0.4) if is_live_or_rec else dimmed
            elif at == "obs_stream":
                if confirm_pending:
                    # Fast 4 Hz warning flash between crimson red and amber gold while awaiting confirmation
                    flash = 0.5 * (1.0 - math.cos(ts * 2.0 * math.pi / 0.25))
                    rgb = blend_rgb((255, 10, 20), (255, 185, 0), flash)
                elif self.obs.streaming or self.obs.starting_stream:
                    rgb = pulse_red
                else:
                    dimmed = blend_rgb((0, 0, 0), base_rgb, 0.28)
                    rgb = blend_rgb(dimmed, (60, 4, 8), pulse * 0.4) if is_live_or_rec else dimmed
            else:
                rgb = base_rgb

            self.last_button_leds[idx] = rgb
            if self.driver.connected and (force or rgb != self._sent_button_leds[idx]):
                self._sent_button_leds[idx] = rgb
                self.driver.set_button_color(idx, rgb[0], rgb[1], rgb[2])
