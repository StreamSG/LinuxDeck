"""Profile and configuration management for LinuxDeck with automatic host hardware/software discovery."""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import asdict, dataclass, field
from typing import Any

from .autodiscover import discover_system_environment

logger = logging.getLogger(__name__)

CONFIG_DIR = os.path.expanduser("~/.config/linuxdeck")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LEGACY_CONFIG_PATH = os.path.expanduser("~/.config/razer-stream-controller/config.json")


@dataclass
class KeyConfig:
    """Configuration for a single 90x90 touch key (0..11) on a page."""

    title: str = "Key"
    icon: str = "default"
    accent_color: str = "#00FF66"
    action_type: str = "none"
    param: str = ""


@dataclass
class DialConfig:
    """Configuration for one of the 6 rotary dials (0..5)."""

    label: str = "VOL"
    accent_color: str = "#00FF66"
    action_type: str = "audio"  # "audio", "sc_dial", "brightness", "page_cycle"
    param: str = "default_sink"
    step: int = 4


@dataclass
class ButtonConfig:
    """Configuration for one of the 8 bottom RGB physical buttons (0..7)."""

    label: str = "Btn"
    color: str = "#00FF66"
    action_type: str = "page"  # "page", "audio_mute", "obs_record", "obs_stream", "media", "command"
    param: str = "0"


@dataclass
class PageConfig:
    """A page of 12 center touch keys (4x3 grid)."""

    name: str = "Main"
    accent_color: str = "#00FF66"
    keys: list[KeyConfig] = field(default_factory=list)


@dataclass
class ProfileConfig:
    """Complete controller profile saved to ~/.config/linuxdeck/config.json."""

    brightness: int = 9
    haptics_enabled: bool = True
    pages: list[PageConfig] = field(default_factory=list)
    dials: list[DialConfig] = field(default_factory=list)
    buttons: list[ButtonConfig] = field(default_factory=list)
    shift_buttons: list[ButtonConfig] = field(default_factory=list)
    twitch_channel: str = ""
    twitch_client_id: str = ""
    twitch_client_secret: str = ""
    show_viewers_on_active_scene: bool = True
    sc_telemetry_enabled: bool = True
    sc_telemetry_host: str = "127.0.0.1"
    sc_telemetry_port: int = 2942
    sc_telemetry_passphrase: str = ""
    sc_auto_page_switch: bool = False


def create_sc_pilot_page() -> PageConfig:
    """Star Citizen 5.0 live cockpit page: flight instruments, mode/quantum/gear/VTOL toggles, & caution."""
    return PageConfig(
        name="SC: Pilot",
        accent_color="#00D2FF",
        keys=[
            KeyConfig("Speed", "chart", "#00E5FF", "sc_gauge", "speed"),
            KeyConfig("Altitude", "chart", "#40C4FF", "sc_gauge", "altitude"),
            KeyConfig("Shields", "ship", "#00E5FF", "sc_gauge", "shields"),
            KeyConfig("Master Mode", "ship", "#B388FF", "sc_toggle", "master_mode"),
            KeyConfig("Landing Gear", "ship", "#00E5FF", "sc_toggle", "gear"),
            KeyConfig("VTOL", "ship", "#FFB300", "sc_toggle", "vtol"),
            KeyConfig("Coupled", "ship", "#00E5FF", "sc_toggle", "coupled"),
            KeyConfig("Quantum", "starmap", "#00D2FF", "sc_toggle", "quantum"),
            KeyConfig("H2 Fuel", "batt", "#00FF66", "sc_gauge", "h2_fuel"),
            KeyConfig("QT Fuel", "starmap", "#00D2FF", "sc_gauge", "qt_fuel"),
            KeyConfig("ATC Call", "comms", "#00FF66", "sc_action", "v_atc_request"),
            KeyConfig("Master Warn", "star", "#FF3355", "sc_annunciator", "summary"),
        ],
    )


def create_sc_ship_vitals_page() -> PageConfig:
    """Star Citizen 5.0 ship systems, pilot vitals, mission, location, and live performance page."""
    return PageConfig(
        name="SC: Ship & Vitals",
        accent_color="#00FF66",
        keys=[
            KeyConfig("Power", "psu", "#00FF66", "sc_toggle", "power"),
            KeyConfig("Engines", "boost", "#00E5FF", "sc_toggle", "engines"),
            KeyConfig("Doors", "lock", "#00E5FF", "sc_toggle", "doors_open"),
            KeyConfig("Lights", "brightness", "#FFD740", "sc_toggle", "lights"),
            KeyConfig("Health", "medcross", "#00FF66", "sc_gauge", "health"),
            KeyConfig("Oxygen", "visor", "#00E5FF", "sc_gauge", "oxygen"),
            KeyConfig("CrimeStat", "lock", "#FF3355", "sc_gauge", "crimestat"),
            KeyConfig("aUEC", "mobiglas", "#00FF66", "sc_gauge", "uec"),
            KeyConfig("Location", "starmap", "#00D2FF", "sc_gauge", "location"),
            KeyConfig("Mission", "mobiglas", "#FFD740", "sc_gauge", "mission"),
            KeyConfig("Radar Ping", "comms", "#00E5FF", "sc_action", "v_invoke_ping:1200"),
            KeyConfig("SC FPS", "gpu", "#00FF66", "sc_gauge", "fps"),
        ],
    )


def create_default_shift_buttons() -> list[ButtonConfig]:
    """Default second-layer shortcuts accessed by holding Circle (Button 0) + Buttons 1..7."""
    return [
        ButtonConfig("Shift ○", "#00E5FF", "page_cycle", "next"),
        ButtonConfig("Page 6", "#00FF66", "page", "5"),
        ButtonConfig("Page 7", "#00D2FF", "page", "6"),
        ButtonConfig("Prev Track", "#00E5FF", "media", "Previous"),
        ButtonConfig("Next Track", "#00E5FF", "media", "Next"),
        ButtonConfig("Mute Out", "#FFB300", "audio_mute", "default_sink"),
        ButtonConfig("Play/Pause", "#1DB954", "media", "PlayPause"),
        ButtonConfig("Mute Mic", "#00E5FF", "audio_mute", "default_source"),
    ]


def create_default_profile() -> ProfileConfig:
    """Auto-discover the host Linux PC's hardware, audio devices, sensors, and apps to build the best profile."""
    sys_info = discover_system_environment()

    scene1 = sys_info.obs_scenes[0] if sys_info.obs_scenes else "Scene"
    scene2 = sys_info.obs_scenes[1] if len(sys_info.obs_scenes) > 1 else "Scene 2"

    fx_tile = (
        KeyConfig("EasyEffects", "eq", "#FFB300", "command", sys_info.easyeffects_cmd)
        if sys_info.has_easyeffects
        else KeyConfig(sys_info.chat_app.title, sys_info.chat_app.icon, sys_info.chat_app.accent_color, "command", sys_info.chat_app.command)
    )

    page_stream = PageConfig(
        name="Stream & OBS",
        accent_color="#00FF66",
        keys=[
            KeyConfig(scene1, "scene", "#00FF66", "obs_scene", scene1),
            KeyConfig(scene2, "scene", "#00E5FF", "obs_scene", scene2),
            KeyConfig("Record", "record", "#FF3355", "obs_record", ""),
            KeyConfig("Stream", "stream", "#B388FF", "obs_stream", ""),
            KeyConfig(sys_info.primary_sink_title, "headset", "#00FF66", "audio_mute", "default_sink"),
            KeyConfig(sys_info.primary_mic_title, "mic", "#00E5FF", "audio_mute", sys_info.primary_mic_query),
            fx_tile,
            KeyConfig("Launch OBS", "obs", "#00FF66", "obs_launch", ""),
            KeyConfig(sys_info.cpu_title, "cpu", "#00FF66", "telemetry", "cpu"),
            KeyConfig(sys_info.gpu_title, "gpu", "#76B900", "telemetry", "gpu"),
            KeyConfig("Play/Pause", "play_pause", "#1DB954", "media", "PlayPause"),
            KeyConfig("Next Track", "next", "#00E5FF", "media", "Next"),
        ],
    )

    # Output routing keys for Page 2 (Audio Mixer)
    out_keys: list[KeyConfig] = []
    for out_lbl, out_qry, out_col in sys_info.output_sinks[:3]:
        out_keys.append(
            KeyConfig(
                out_lbl,
                "eq" if "easyfx" in out_lbl.lower() else "speaker",
                out_col,
                "audio_default_sink",
                out_qry,
            )
        )
    while len(out_keys) < 3:
        out_keys.append(KeyConfig("Default Out", "speaker", "#00FF66", "audio_default_sink", "default_sink"))

    page_audio = PageConfig(
        name="Audio Mixer",
        accent_color="#00E5FF",
        keys=[
            KeyConfig(sys_info.primary_sink_title, "headset", "#00FF66", "audio_mute", sys_info.primary_sink_query),
            KeyConfig(sys_info.primary_mic_title, "mic", "#00E5FF", "audio_mute", sys_info.primary_mic_query),
            KeyConfig(sys_info.secondary_mic_title, "mic", "#40C4FF", "audio_mute", sys_info.secondary_mic_query),
            KeyConfig(
                "EasyFX Sink" if sys_info.has_easyeffects else "Master Out",
                "eq" if sys_info.has_easyeffects else "speaker",
                "#FFB300",
                "audio_mute",
                "easyeffects_sink" if sys_info.has_easyeffects else "default_sink",
            ),
            KeyConfig(sys_info.chat_app.title, "discord", "#7289DA", "audio_mute", "app:chat"),
            KeyConfig(sys_info.browser_app.title, "browser", "#FFAB40", "audio_mute", "app:browser"),
            KeyConfig(f"{sys_info.game_app.title} Audio", "steam", "#66C0F4", "audio_mute", "app:game"),
            KeyConfig(
                "EasyFX Mic" if sys_info.has_easyeffects else "Music Audio",
                "eq" if sys_info.has_easyeffects else "play_pause",
                "#B388FF",
                "audio_mute",
                "easyeffects_source" if sys_info.has_easyeffects else "app:music",
            ),
            out_keys[0],
            out_keys[1],
            out_keys[2],
            fx_tile,
        ],
    )

    extra_sensor_tile = (
        KeyConfig(sys_info.psu_title, "psu", "#B388FF", "telemetry", "psu_temp")
        if sys_info.has_psu_sensor
        else KeyConfig("Battery", "temp", "#00FF66", "telemetry", "battery")
        if sys_info.has_battery
        else KeyConfig("CPU Temp 2", "temp", "#B388FF", "telemetry", "cpu_temp")
    )

    page_telemetry = PageConfig(
        name="System Stats",
        accent_color="#B388FF",
        keys=[
            KeyConfig(sys_info.cpu_title, "cpu", "#00FF66", "telemetry", "cpu"),
            KeyConfig("CPU Temp", "temp", "#FF6E40", "telemetry", "cpu_temp"),
            KeyConfig(sys_info.gpu_title, "gpu", "#76B900", "telemetry", "gpu"),
            KeyConfig("GPU VRAM", "ram", "#76B900", "telemetry", "vram"),
            KeyConfig("System RAM", "ram", "#00E5FF", "telemetry", "ram"),
            KeyConfig("Drive Temp", "temp", "#FFB300", "telemetry", "nvme_temp"),
            extra_sensor_tile,
            KeyConfig("Net Down", "net", "#00E5FF", "telemetry", "net_down"),
            KeyConfig("Net Up", "net", "#B388FF", "telemetry", "net_up"),
            KeyConfig("Clock", "clock", "#00FF66", "telemetry", "clock"),
            KeyConfig("Dim Deck", "brightness", "#40C4FF", "brightness_delta", "-2"),
            KeyConfig("Bright Deck", "brightness", "#FFD740", "brightness_delta", "+2"),
        ],
    )

    page_macros = PageConfig(
        name="Media & Apps",
        accent_color="#FFB300",
        keys=[
            KeyConfig("Prev Track", "prev", "#00E5FF", "media", "Previous"),
            KeyConfig("Play/Pause", "play_pause", "#1DB954", "media", "PlayPause"),
            KeyConfig("Next Track", "next", "#00E5FF", "media", "Next"),
            KeyConfig("Stop Media", "play", "#FF5252", "media", "Stop"),
            KeyConfig("OBS Studio", "obs", "#00FF66", "obs_launch", ""),
            KeyConfig(sys_info.chat_app.title, sys_info.chat_app.icon, sys_info.chat_app.accent_color, "command", sys_info.chat_app.command),
            KeyConfig(sys_info.game_app.title, sys_info.game_app.icon, sys_info.game_app.accent_color, "command", sys_info.game_app.command),
            fx_tile,
            KeyConfig(sys_info.extra_app.title, sys_info.extra_app.icon, sys_info.extra_app.accent_color, "command", sys_info.extra_app.command),
            KeyConfig("Terminal", "terminal", "#00FF66", "command", sys_info.terminal_cmd),
            KeyConfig("Screenshot", "camera", "#B388FF", "command", sys_info.screenshot_cmd),
            KeyConfig("Lock PC", "lock", "#FF5252", "command", sys_info.lock_cmd),
        ],
    )

    page_sc = PageConfig(
        name="Star Citizen",
        accent_color="#00D2FF",
        keys=[
            KeyConfig("mobiGlas", "mobiglas", "#00E5FF", "keybind", "F1"),
            KeyConfig("Starmap", "starmap", "#00D2FF", "keybind", "F2"),
            KeyConfig("Comms", "comms", "#40C4FF", "keybind", "F11"),
            KeyConfig("Chat HUD", "discord", "#7289DA", "keybind", "F12"),
            KeyConfig("Accept [", "check", "#00FF66", "keybind", "LBracket"),
            KeyConfig("Decline ]", "close", "#FF3355", "keybind", "RBracket"),
            KeyConfig("3rd Cam", "camera", "#B388FF", "keybind", "F4"),
            KeyConfig("Wipe Visor", "visor", "#00E5FF", "keybind", "LAlt+X"),
            KeyConfig("Helmet", "visor", "#FFB300", "keybind", "LAlt+H"),
            KeyConfig("Inspect", "keybind", "#40C4FF", "keybind", sys_info.sc_inspect_key),
            KeyConfig("Salute", "star", "#FFD740", "keybind", sys_info.sc_salute_key),
            KeyConfig("Launch SC", "ship", "#00FF66", "command", sys_info.sc_launch_cmd),
        ],
    )

    dial_2 = (
        DialConfig("EASYFX", "#FFB300", "audio", "easyeffects_sink", 4)
        if sys_info.has_easyeffects
        else DialConfig("GAMES", "#66C0F4", "audio", "app:game", 4)
    )

    dials = [
        DialConfig(sys_info.primary_sink_dial, "#00FF66", "audio", "default_sink", 4),
        DialConfig(sys_info.primary_mic_dial, "#00E5FF", "audio", sys_info.primary_mic_query, 4),
        dial_2,
        DialConfig(sys_info.chat_app.title[:8].upper(), "#7289DA", "audio", "app:chat", 4),
        DialConfig(sys_info.browser_app.title[:8].upper(), "#FFAB40", "audio", "app:browser", 4),
        DialConfig("BRIGHT", "#B388FF", "brightness", "", 1),
    ]

    buttons = [
        ButtonConfig("Next Page", "#00FF00", "page_cycle", "next"),
        ButtonConfig("Page 1: OBS", "#00FF66", "page", "0"),
        ButtonConfig("Page 2: Audio", "#00E5FF", "page", "1"),
        ButtonConfig("Page 3: Stats", "#B388FF", "page", "2"),
        ButtonConfig("Page 4: Apps", "#FFB300", "page", "3"),
        ButtonConfig("Page 5: SC", "#00D2FF", "page", "4"),
        ButtonConfig("Go Live", "#B388FF", "obs_stream", ""),
        ButtonConfig("OBS Record", "#FF3355", "obs_record", ""),
    ]

    return ProfileConfig(
        brightness=9,
        haptics_enabled=True,
        pages=[page_stream, page_audio, page_telemetry, page_macros, page_sc],
        dials=dials,
        buttons=buttons,
        shift_buttons=create_default_shift_buttons(),
    )


def load_profile(path: str = CONFIG_PATH, force_autoconfig: bool = False) -> ProfileConfig:
    """Load ProfileConfig from JSON, migrating legacy config or running auto-discovery on first launch."""
    if force_autoconfig:
        prof = create_default_profile()
        save_profile(prof, path)
        return prof

    if not os.path.exists(path) and os.path.exists(LEGACY_CONFIG_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.copy2(LEGACY_CONFIG_PATH, path)

    if not os.path.exists(path):
        prof = create_default_profile()
        save_profile(prof, path)
        return prof

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw: dict[str, Any] = json.load(f)
        pages = []
        for p in raw.get("pages", []):
            keys = [KeyConfig(**k) for k in p.get("keys", [])]
            while len(keys) < 12:
                keys.append(KeyConfig())
            pages.append(
                PageConfig(
                    name=p.get("name", "Page"),
                    accent_color=p.get("accent_color", "#00FF66"),
                    keys=keys[:12],
                )
            )
        dials = [DialConfig(**d) for d in raw.get("dials", [])]
        buttons = [ButtonConfig(**b) for b in raw.get("buttons", [])]
        shift_buttons = [ButtonConfig(**b) for b in raw.get("shift_buttons", [])]
        default_prof = create_default_profile()
        if not pages:
            pages = default_prof.pages
        if len(dials) < 6:
            dials = default_prof.dials
        if len(buttons) < 8:
            buttons = default_prof.buttons
        if len(shift_buttons) < 8:
            defaults_shift = create_default_shift_buttons()
            while len(shift_buttons) < 8:
                shift_buttons.append(defaults_shift[len(shift_buttons)])
        return ProfileConfig(
            brightness=int(raw.get("brightness", 9)),
            haptics_enabled=bool(raw.get("haptics_enabled", True)),
            pages=pages,
            dials=dials[:6],
            buttons=buttons[:8],
            shift_buttons=shift_buttons[:8],
            twitch_channel=str(raw.get("twitch_channel", "") or ""),
            twitch_client_id=str(raw.get("twitch_client_id", "") or ""),
            twitch_client_secret=str(raw.get("twitch_client_secret", "") or ""),
            show_viewers_on_active_scene=bool(raw.get("show_viewers_on_active_scene", True)),
            sc_telemetry_enabled=bool(raw.get("sc_telemetry_enabled", True)),
            sc_telemetry_host=str(raw.get("sc_telemetry_host", "127.0.0.1") or "127.0.0.1"),
            sc_telemetry_port=int(raw.get("sc_telemetry_port", 2942) or 2942),
            sc_telemetry_passphrase=str(raw.get("sc_telemetry_passphrase", "") or ""),
            sc_auto_page_switch=bool(raw.get("sc_auto_page_switch", False)),
        )
    except Exception as exc:
        logger.error("Failed to load config %s (%s), generating auto-discovered profile.", path, exc)
        return create_default_profile()


def save_profile(profile: ProfileConfig, path: str = CONFIG_PATH) -> None:
    """Persist ProfileConfig to JSON."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    has_secret = bool(
        str(profile.twitch_client_secret or "").strip()
        or str(profile.sc_telemetry_passphrase or "").strip()
    )
    if has_secret:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(profile), f, indent=2)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(profile), f, indent=2)
