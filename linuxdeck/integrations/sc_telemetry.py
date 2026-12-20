"""Native Star Citizen 5.0 gRPC Telemetry API client, passphrase auto-discovery, and field formatters.

Implements `sc.game.telemetry.v1.GameTelemetryService` (Telemetry API 5.0.x):
  - `TelemetryStream`: real-time 20-30 Hz telemetry frame streaming on 127.0.0.1:2942
  - `ListTriggerableActions`: authoritative discovery of triggerable game actions
  - `TriggerGameAction`: direct action invocation (tap or holdable `hold_ms` up to 10s)
  - Automatic passphrase discovery from Linux Wine/LUG/Proton Star Citizen `attributes.xml` / `user.cfg`
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import psutil

try:
    import grpc

    from .sc_proto.sc.game.telemetry.v1 import api_pb2, api_pb2_grpc, types_pb2

    GRPC_AVAILABLE = True
except Exception:  # pragma: no cover - graceful degradation if grpcio missing
    grpc = None  # type: ignore[assignment]
    api_pb2 = None  # type: ignore[assignment]
    api_pb2_grpc = None  # type: ignore[assignment]
    types_pb2 = None  # type: ignore[assignment]
    GRPC_AVAILABLE = False

logger = logging.getLogger(__name__)

DEFAULT_SC_HOST = "127.0.0.1"
DEFAULT_SC_PORT = 2942
PASSPHRASE_MAX_BYTES = 128
STALE_TIMEOUT_SEC = 5.0
SPACE_ALTITUDE_SENTINEL = 1_000_000.0

# Built-in fallback catalog of Star Citizen 5.0 triggerable actions (from CIG StarDeck actions.toml).
# At runtime, ListTriggerableActions overrides this with the running game's authoritative list.
# Tuple: (action_name, category, holdable, friendly_label)
SC_BUILTIN_ACTIONS: list[tuple[str, str, bool, str]] = [
    # Lights
    ("v_lights", "lights_controller", False, "Ship Lights Toggle"),
    ("v_lights_on", "lights_controller", False, "Ship Lights On"),
    ("v_lights_off", "lights_controller", False, "Ship Lights Off"),
    # Player
    ("mobiglas", "player", False, "mobiGlas"),
    ("v_starmap", "player", False, "Starmap"),
    ("toggleEquipHelmet", "player", False, "Toggle Helmet"),
    ("toggle_flashlight", "player", False, "Flashlight"),
    ("visor_wipe", "player", False, "Wipe Visor"),
    ("pc_pit_inventory", "player_choice", False, "Inventory"),
    # Seat & Doors & Operator Modes
    ("v_toggle_all_doors", "seat_general", False, "Toggle All Doors"),
    ("v_open_all_doors", "seat_general", False, "Open All Doors"),
    ("v_close_all_doors", "seat_general", False, "Close All Doors"),
    ("v_toggle_all_doorlocks", "seat_general", False, "Toggle Door Locks"),
    ("v_lock_all_doors", "seat_general", False, "Lock All Doors"),
    ("v_unlock_all_doors", "seat_general", False, "Unlock All Doors"),
    ("v_toggle_all_portlocks", "seat_general", False, "Toggle Port Locks"),
    ("v_light_amplification_toggle", "seat_general", False, "Night Vision Toggle"),
    ("v_operator_mode_cycle_forward", "seat_general", False, "Next Operator Mode"),
    ("v_operator_mode_cycle_back", "seat_general", False, "Prev Operator Mode"),
    ("v_set_flight_mode", "seat_general", False, "Mode: Flight"),
    ("v_set_guns_mode", "seat_general", False, "Mode: Guns"),
    ("v_set_quantum_mode", "seat_general", False, "Mode: Quantum"),
    ("v_set_scan_mode", "seat_general", False, "Mode: Scan"),
    ("v_set_mining_mode", "seat_general", False, "Mode: Mining"),
    ("v_set_salvage_mode", "seat_general", False, "Mode: Salvage"),
    ("v_set_refuel_mode", "seat_general", False, "Mode: Refuel"),
    ("v_enter_remote_turret_1", "seat_general", False, "Remote Turret 1"),
    ("v_enter_remote_turret_2", "seat_general", False, "Remote Turret 2"),
    ("v_enter_remote_turret_3", "seat_general", False, "Remote Turret 3"),
    ("v_emergency_exit", "seat_general", False, "Emergency Exit"),
    ("v_eject", "seat_general", False, "Eject"),
    # Spaceship General & Docking
    ("v_flightready", "spaceship_general", False, "Flight Ready"),
    ("v_self_destruct", "spaceship_general", False, "Self Destruct"),
    ("v_toggle_docking_request", "spaceship_docking", False, "Request Docking"),
    # Spaceship Movement & IFCS
    ("v_atc_request", "spaceship_movement", False, "Request ATC"),
    ("v_atc_loading_area_request", "spaceship_movement", False, "ATC Loading Area"),
    ("v_toggle_landing_system", "spaceship_movement", False, "Landing Gear Toggle"),
    ("v_deploy_landing_system", "spaceship_movement", False, "Landing Gear Deploy"),
    ("v_retract_landing_system", "spaceship_movement", False, "Landing Gear Retract"),
    ("v_vtol_toggle", "spaceship_movement", False, "VTOL Toggle"),
    ("v_transform_cycle", "spaceship_movement", False, "Transform Ship"),
    ("v_master_mode_cycle", "spaceship_movement", False, "Cycle Master Mode"),
    ("v_master_mode_set_scm", "spaceship_movement", False, "Master Mode: SCM"),
    ("v_master_mode_set_nav", "spaceship_movement", False, "Master Mode: NAV"),
    ("v_ifcs_vector_decoupling_toggle", "spaceship_movement", False, "Coupled / Decoupled"),
    ("v_ifcs_toggle_esp", "spaceship_movement", False, "IFCS ESP Toggle"),
    ("v_ifcs_toggle_gforce_safety", "spaceship_movement", False, "G-Safe Toggle"),
    ("v_ifcs_speed_limiter_toggle", "spaceship_movement", False, "Speed Limiter Toggle"),
    ("v_ifcs_speed_limiter_up", "spaceship_movement", True, "Speed Limiter Up"),
    ("v_ifcs_speed_limiter_down", "spaceship_movement", True, "Speed Limiter Down"),
    ("v_ifcs_proximity_assist_toggle", "spaceship_movement", False, "Prox Assist Toggle"),
    ("v_ifcs_stability_toggle", "spaceship_movement", False, "Stability Toggle"),
    ("v_ifcs_gravity_compensation_toggle", "spaceship_movement", False, "Gravity Comp Toggle"),
    ("v_ifcs_wind_compensation_toggle", "spaceship_movement", False, "Wind Comp Toggle"),
    ("v_ifcs_core_toggle", "spaceship_movement", False, "IFCS Core Toggle"),
    ("v_ifcs_reset_gmeter_max", "spaceship_movement", False, "Reset Peak G-Meter"),
    ("v_flight_advanced_hud_toggle", "spaceship_movement", False, "Advanced HUD Toggle"),
    # Spaceship Power
    ("v_power_toggle", "spaceship_power", False, "Power Toggle"),
    ("v_power_set_on", "spaceship_power", False, "Power On"),
    ("v_power_set_off", "spaceship_power", False, "Power Off"),
    ("v_power_toggle_thrusters", "spaceship_power", False, "Engines Toggle"),
    ("v_power_toggle_shields", "spaceship_power", False, "Shields Toggle"),
    ("v_power_toggle_weapons", "spaceship_power", False, "Weapons Toggle"),
    # Quantum, Radar, Scanning, Hailing
    ("v_toggle_qdrive_engagement", "spaceship_quantum", False, "Engage Quantum"),
    ("v_invoke_ping", "spaceship_radar", True, "Radar Ping"),
    ("v_scanning_trigger_scan", "spaceship_scanning", True, "Trigger Scan"),
    ("v_inc_scan_focus_level", "spaceship_scanning", False, "Scan Focus +"),
    ("v_dec_scan_focus_level", "spaceship_scanning", False, "Scan Focus -"),
    ("v_target_hail", "spaceship_target_hailing", False, "Hail Target"),
    # Weapons
    ("v_weapon_gimbals_state_toggle", "spaceship_weapons", False, "Gimbals Toggle"),
    ("v_weapon_staggered_fire_toggle", "spaceship_weapons", False, "Staggered Fire"),
    ("v_weapon_pip_toggle_lead_lag", "spaceship_weapons", False, "Lead / Lag Pips"),
    ("v_weapon_pip_combination_type_toggle", "spaceship_weapons", False, "Single / Split Pips"),
    ("v_weapon_pip_prec_line_toggle", "spaceship_weapons", False, "Precision Lines"),
    ("v_weapon_pip_fade_toggle", "spaceship_weapons", False, "Fading Pips"),
    ("v_weapon_ui_scale_toggle", "spaceship_weapons", False, "Magnified Weapon UI"),
    # Mining
    ("v_toggle_mining_laser_type", "spaceship_mining", False, "Mining Laser Mode"),
    ("v_mining_use_consumable1", "spaceship_mining", False, "Mining Module 1"),
    ("v_mining_use_consumable2", "spaceship_mining", False, "Mining Module 2"),
    ("v_mining_use_consumable3", "spaceship_mining", False, "Mining Module 3"),
    ("v_jettison_volatile_cargo", "spaceship_mining", False, "Jettison Volatile"),
    # Salvage
    ("v_salvage_toggle_gimbal_mode", "spaceship_salvage", False, "Salvage Gimbal"),
    ("v_salvage_focus_all_heads", "spaceship_salvage", False, "Salvage All Heads"),
    ("v_salvage_focus_fracture", "spaceship_salvage", False, "Salvage Fracture"),
    ("v_salvage_focus_disintegrate", "spaceship_salvage", False, "Salvage Disintegrate"),
    ("v_salvage_cycle_modifiers_focused", "spaceship_salvage", False, "Salvage Cycle Mod"),
    # Tracking & FOIP
    ("headtrack_enabled", "player_input_optical_tracking", False, "Head Tracking Toggle"),
    ("headtrack_recenter_device", "player_input_optical_tracking", False, "Recenter Headtrack"),
    ("hmd_toggle", "player_input_optical_tracking", False, "VR HMD Toggle"),
    ("hmd_recenter", "player_input_optical_tracking", False, "Recenter VR HMD"),
    ("foip_pushtotalk", "player_input_optical_tracking", True, "VOIP Push-to-Talk"),
    # Emotes
    ("emote_salute", "player_emotes", False, "Emote: Salute"),
    ("emote_wave", "player_emotes", False, "Emote: Wave"),
    ("emote_sit", "player_emotes", False, "Emote: Sit"),
    ("emote_atease", "player_emotes", False, "Emote: At Ease"),
    ("emote_cheer", "player_emotes", False, "Emote: Cheer"),
    ("emote_dance", "player_emotes", False, "Emote: Dance"),
]

# State toggle registry: toggle_id -> (short_label, action_name, icon, accent_color)
SC_STATE_TOGGLES: dict[str, tuple[str, str, str, str]] = {
    "gear": ("Gear", "v_toggle_landing_system", "ship", "#00E5FF"),
    "vtol": ("VTOL", "v_vtol_toggle", "ship", "#FFB300"),
    "lights": ("Lights", "v_lights", "brightness", "#FFD740"),
    "doors_open": ("Doors", "v_toggle_all_doors", "lock", "#00E5FF"),
    "doors_lock": ("Door Lock", "v_toggle_all_doorlocks", "lock", "#FFB300"),
    "power": ("Power", "v_power_toggle", "psu", "#00FF66"),
    "engines": ("Engines", "v_power_toggle_thrusters", "boost", "#00E5FF"),
    "shields": ("Shields", "v_power_toggle_shields", "ship", "#40C4FF"),
    "weapons": ("Weapons", "v_power_toggle_weapons", "star", "#FF5252"),
    "coupled": ("Coupled", "v_ifcs_vector_decoupling_toggle", "ship", "#00E5FF"),
    "esp": ("ESP", "v_ifcs_toggle_esp", "ship", "#00FF66"),
    "gsafe": ("G-Safe", "v_ifcs_toggle_gforce_safety", "ship", "#FFB300"),
    "speed_limiter": ("Spd Lim", "v_ifcs_speed_limiter_toggle", "chart", "#00E5FF"),
    "proximity_assist": ("Prox Ast", "v_ifcs_proximity_assist_toggle", "ship", "#FFB300"),
    "stability": ("Stability", "v_ifcs_stability_toggle", "ship", "#00FF66"),
    "gravity_comp": ("Grav Cmp", "v_ifcs_gravity_compensation_toggle", "ship", "#40C4FF"),
    "wind_comp": ("Wind Cmp", "v_ifcs_wind_compensation_toggle", "ship", "#40C4FF"),
    "ifcs_core": ("IFCS Core", "v_ifcs_core_toggle", "cpu", "#00FF66"),
    "light_amp": ("Night Vis", "v_light_amplification_toggle", "visor", "#00FF66"),
    "gimbals": ("Gimbals", "v_weapon_gimbals_state_toggle", "star", "#FF6E40"),
    "staggered_fire": ("Stagger", "v_weapon_staggered_fire_toggle", "star", "#FF6E40"),
    "lead_lag": ("Pip Mode", "v_weapon_pip_toggle_lead_lag", "star", "#FFB300"),
    "master_mode": ("Mode", "v_master_mode_cycle", "ship", "#B388FF"),
    "quantum": ("Quantum", "v_toggle_qdrive_engagement", "starmap", "#00D2FF"),
    "operator_mode": ("Op Mode", "v_operator_mode_cycle_forward", "ship", "#00E5FF"),
    "transform": ("Transform", "v_transform_cycle", "ship", "#B388FF"),
}

# Gauge / readout registry: gauge_id -> (short_label, icon, accent_color)
SC_GAUGE_DEFS: dict[str, tuple[str, str, str]] = {
    "speed": ("Speed", "chart", "#00E5FF"),
    "altitude": ("Altitude", "chart", "#40C4FF"),
    "radar_alt": ("Radar Alt", "chart", "#00D2FF"),
    "vsi": ("Vert Spd", "chart", "#00E5FF"),
    "heading": ("Heading", "starmap", "#00FF66"),
    "atmo_density": ("Atmo", "chart", "#40C4FF"),
    "g_meter": ("G-Force", "boost", "#FFB300"),
    "boost": ("Boost", "boost", "#FF6E40"),
    "shields": ("Shields", "ship", "#00E5FF"),
    "hull": ("Hull", "ship", "#00FF66"),
    "h2_fuel": ("H2 Fuel", "batt", "#00FF66"),
    "qt_fuel": ("QT Fuel", "starmap", "#00D2FF"),
    "ship_name": ("Ship", "ship", "#00D2FF"),
    "countermeasures": ("CMs", "star", "#FFB300"),
    "health": ("Health", "medcross", "#00FF66"),
    "oxygen": ("Oxygen", "visor", "#00E5FF"),
    "hunger": ("Hunger", "batt", "#FFB300"),
    "thirst": ("Thirst", "batt", "#40C4FF"),
    "heart_rate": ("Heart", "medcross", "#FF5252"),
    "body_temp": ("Body Temp", "temp", "#FFB300"),
    "crimestat": ("CrimeStat", "lock", "#FF3355"),
    "uec": ("aUEC", "mobiglas", "#00FF66"),
    "pilot": ("Pilot", "visor", "#00E5FF"),
    "location": ("Location", "starmap", "#00D2FF"),
    "jurisdiction": ("Law", "comms", "#40C4FF"),
    "ext_temp": ("Env Temp", "temp", "#00E5FF"),
    "gravity": ("Gravity", "chart", "#B388FF"),
    "mission": ("Mission", "mobiglas", "#FFD740"),
    "game_status": ("SC 5.0", "ship", "#00FF66"),
    "fps": ("SC FPS", "gpu", "#00FF66"),
    "server_fps": ("Srv FPS", "net", "#00E5FF"),
    "vram": ("SC VRAM", "ram", "#76B900"),
}

# Ship warning panel annunciators
SC_ANNUNCIATOR_DEFS: dict[str, tuple[str, str]] = {
    "summary": ("WARN", "Master Caution"),
    "pwr": ("PWR", "Power Warning"),
    "wpn": ("WPN", "Weapons Warning"),
    "thr": ("THR", "Thrusters Warning"),
    "shld": ("SHLD", "Shields Warning"),
    "cool": ("COOL", "Coolers Warning"),
    "qdrv": ("QDRV", "Quantum Drive Warning"),
    "radr": ("RADR", "Radar Warning"),
    "prox": ("PROX", "Proximity Alert"),
    "hit": ("HIT", "Incoming Hit"),
    "misl": ("MISL", "Missile Warning"),
}

# Rotary dial modes for Star Citizen 5.0
SC_DIAL_MODES: dict[str, tuple[str, list[str]]] = {
    "flight": ("FLIGHT", ["speed", "altitude", "radar_alt", "heading", "vsi", "g_meter"]),
    "ship": ("SHIP", ["shields", "hull", "h2_fuel", "qt_fuel", "boost"]),
    "pilot": ("PILOT", ["health", "oxygen", "hunger", "thirst", "heart_rate", "crimestat"]),
    "nav": ("NAV", ["location", "mission", "fps", "server_fps"]),
    "speed_limiter": ("SPD LIM", []),
    "operator_mode": ("OP MODE", []),
    "scan_focus": ("SCAN", []),
}


def validate_passphrase(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Trim and validate a Star Citizen telemetry passphrase.

    Returns (cleaned_or_none, error_message_or_none).
    Never includes the passphrase in error messages.
    """
    trimmed = str(raw or "").strip()
    if not trimmed:
        return None, None
    encoded = trimmed.encode("utf-8", errors="replace")
    if any(b < 0x20 or b > 0x7E for b in encoded):
        return None, "Passphrase may contain only printable ASCII characters."
    if len(encoded) > PASSPHRASE_MAX_BYTES:
        return None, f"Passphrase exceeds {PASSPHRASE_MAX_BYTES} characters."
    return trimmed, None


def _child_ci(parent: str, name: str) -> Optional[str]:
    """Case-insensitive child directory/file lookup (handles Wine/Linux casing differences)."""
    try:
        target = name.lower()
        for entry in os.listdir(parent):
            if entry.lower() == target:
                return os.path.join(parent, entry)
    except OSError:
        return None
    return None


def find_sc_install_roots() -> list[str]:
    """Discover Star Citizen channel roots (LIVE, PTU, EPTU, TECH-PREVIEW) on Linux Wine/LUG/Proton."""
    candidates: list[str] = []

    # 1. Check running StarCitizen.exe process first
    try:
        for proc in psutil.process_iter(["name", "exe", "cmdline"]):
            pname = str(proc.info.get("name") or "").lower()
            cmdline = " ".join(proc.info.get("cmdline") or [])
            if "starcitizen.exe" in pname or "starcitizen.exe" in cmdline.lower():
                for token in (proc.info.get("cmdline") or []):
                    tl = token.lower()
                    if "bin64" in tl and "starcitizen.exe" in tl:
                        # Convert Windows drive_c path if possible or use direct POSIX path
                        if os.path.exists(token):
                            root = os.path.dirname(os.path.dirname(token))
                            if os.path.isdir(root) and root not in candidates:
                                candidates.append(root)
    except Exception:
        pass

    # 2. Standard Linux LUG / Lutris / Wine prefix locations
    home = os.path.expanduser("~")
    prefix_roots = [
        os.path.join(home, "Games", "star-citizen", "drive_c", "Program Files", "Roberts Space Industries", "StarCitizen"),
        os.path.join(home, "Games", "StarCitizen", "drive_c", "Program Files", "Roberts Space Industries", "StarCitizen"),
        os.path.join(home, ".wine", "drive_c", "Program Files", "Roberts Space Industries", "StarCitizen"),
    ]
    for base in prefix_roots:
        if not os.path.isdir(base):
            continue
        for channel in ("LIVE", "PTU", "EPTU", "TECH-PREVIEW", "HOTFIX"):
            ch_dir = _child_ci(base, channel)
            if ch_dir and os.path.isdir(ch_dir) and ch_dir not in candidates:
                candidates.append(ch_dir)

    return candidates


def parse_passphrase_from_attributes_xml(xml_text: str) -> Optional[str]:
    """Extract GameTelemetryPassphrase from a Star Citizen attributes.xml file."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # Fallback regex if attributes.xml has minor non-standard XML artifacts
        m = re.search(
            r'<Attr\b[^>]*\bname="GameTelemetryPassphrase"[^>]*\bvalue="([^"]*)"',
            xml_text,
        )
        if not m:
            m = re.search(
                r'<Attr\b[^>]*\bvalue="([^"]*)"[^>]*\bname="GameTelemetryPassphrase"',
                xml_text,
            )
        if m:
            cleaned, err = validate_passphrase(m.group(1))
            return cleaned if not err else None
        return None

    for elem in root.iter("Attr"):
        if elem.attrib.get("name") == "GameTelemetryPassphrase":
            cleaned, err = validate_passphrase(elem.attrib.get("value", ""))
            return cleaned if not err else None
    return None


def parse_passphrase_from_user_cfg(cfg_text: str) -> Optional[str]:
    """Extract server.game.telemetry.passphrase from a Star Citizen user.cfg file."""
    for raw_line in cfg_text.splitlines():
        line = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"^server\.game\.telemetry\.passphrase\s*(?:=|\s)\s*(.+)$", line, re.IGNORECASE)
        if m:
            val = m.group(1).strip().strip('"').strip("'")
            cleaned, err = validate_passphrase(val)
            return cleaned if not err else None
    return None


def discover_sc_passphrase(roots: Optional[list[str]] = None) -> tuple[Optional[str], str]:
    """Search Star Citizen profile attributes.xml and user.cfg for a telemetry passphrase.

    Returns (passphrase_or_none, source_label).
    """
    search_roots = roots if roots is not None else find_sc_install_roots()
    profile_candidates: list[tuple[float, str, str]] = []

    for root in search_roots:
        channel = os.path.basename(root.rstrip("/\\")) or "SC"
        user_dir = _child_ci(root, "USER")
        if user_dir and os.path.isdir(user_dir):
            client_dir = _child_ci(user_dir, "Client")
            if client_dir and os.path.isdir(client_dir):
                try:
                    for client_id in os.listdir(client_dir):
                        c_path = os.path.join(client_dir, client_id)
                        if not os.path.isdir(c_path):
                            continue
                        prof_dir = _child_ci(c_path, "Profiles")
                        def_dir = _child_ci(prof_dir, "default") if prof_dir else None
                        attr_file = _child_ci(def_dir, "attributes.xml") if def_dir else None
                        if attr_file and os.path.isfile(attr_file):
                            try:
                                mtime = os.path.getmtime(attr_file)
                            except OSError:
                                mtime = 0.0
                            profile_candidates.append((mtime, attr_file, f"{channel}/attributes.xml"))
                except OSError:
                    pass

    # Newest modified profile wins
    profile_candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path, label in profile_candidates:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                pw = parse_passphrase_from_attributes_xml(f.read())
            if pw:
                return pw, label
        except OSError:
            continue

    # Fallback: user.cfg / USER.cfg in channel root
    for root in search_roots:
        channel = os.path.basename(root.rstrip("/\\")) or "SC"
        cfg_file = _child_ci(root, "user.cfg")
        if cfg_file and os.path.isfile(cfg_file):
            try:
                with open(cfg_file, "r", encoding="utf-8", errors="ignore") as f:
                    pw = parse_passphrase_from_user_cfg(f.read())
                if pw:
                    return pw, f"{channel}/user.cfg"
            except OSError:
                continue

    return None, ""


@dataclass
class SCTelemetrySnapshot:
    """Latest normalized Star Citizen 5.0 telemetry state for rendering & event handling."""

    connection_state: str = "OFFLINE"  # OFFLINE, CONNECTING, CONNECTED, STALE, AUTH_REQUIRED, RATE_LIMITED, DISABLED
    last_error: str = ""
    passphrase_source: str = ""
    sequence: int = 0
    game_time_unix_ms: int = 0
    last_frame_mono: float = 0.0
    is_stale: bool = False

    # GameFrame
    game_state: str = "UNSPECIFIED"  # FRONT_END, LOADING, IN_GAME
    menu_open: bool = False
    game_mode: str = ""
    debug_enabled: bool = False
    fps: float = 0.0
    frame_time_ms: float = 0.0
    main_thread_ms: float = 0.0
    render_thread_ms: float = 0.0
    gpu_ms: Optional[float] = None
    vram_used_mb: Optional[int] = None
    vram_budget_mb: Optional[int] = None
    ping_ms: Optional[float] = None
    packet_loss_pct: Optional[float] = None
    server_fps: Optional[float] = None
    shard_id: str = ""
    shard_name: str = ""

    # ActorFrame
    has_actor: bool = False
    player_name: str = ""
    locomotion: str = "UNSPECIFIED"  # ON_FOOT, EVA, SEATED
    crew_role: str = "UNSPECIFIED"  # PILOT, GUNNER, CREW
    operator_mode: str = "UNSPECIFIED"
    seat_name: str = ""
    uec_balance: int = 0
    crime_stat: int = 0
    is_dead: bool = False
    is_downed: bool = False

    health_pct: float = 100.0
    oxygen_pct: float = 100.0
    hunger_pct: float = 100.0
    thirst_pct: float = 100.0
    body_temp_c: float = 37.0
    heart_rate: float = 70.0
    gravity: float = 1.0
    pressure: float = 1.0
    intoxication_level: int = 0

    ext_temp_c: float = 20.0
    ambient_radiation: float = 0.0
    breathable_atmo: bool = True

    location_hierarchy: list[str] = field(default_factory=list)
    location_short: str = ""
    jurisdiction: str = ""
    armistice_zone: bool = False

    # Cached tracked contract (details are sent once per revision)
    has_contract: bool = False
    contract_revision: int = 0
    contract_title: str = ""
    contract_giver: str = ""
    contract_objective: str = ""
    contract_done: int = 0
    contract_total: int = 0
    contract_ends_at_ms: Optional[int] = None

    # VehicleFrame
    has_vehicle: bool = False
    vehicle_name: str = ""
    vehicle_class: str = ""
    vehicle_manufacturer: str = ""
    vehicle_type: str = "UNSPECIFIED"
    lights_enabled: bool = False
    has_doors: bool = False
    doors_open: str = "UNSPECIFIED"  # OPENED, CLOSED
    doors_locked: str = "UNSPECIFIED"  # LOCKED, UNLOCKED
    hull_health: Optional[float] = None  # 0.0..1.0
    shield_level: Optional[float] = None  # 0.0..1.0
    shield_faces: list[float] = field(default_factory=list)

    is_landed: bool = False
    gear_state: str = "UNSPECIFIED"
    vtol_state: str = "UNSPECIFIED"
    transform_state: str = "UNSPECIFIED"

    speed_mps: float = 0.0
    speed_kmh: float = 0.0
    h2_fuel: float = 0.0  # 0.0..1.0
    qt_fuel: Optional[float] = None  # 0.0..1.0
    g_current: Optional[float] = None
    g_max: Optional[float] = None
    boost_engaged: bool = False
    boost_output: float = 0.0
    boost_reserves: float = 0.0
    boost_critical: bool = False
    altitude_m: Optional[float] = None
    radar_alt_m: float = 0.0
    vsi_mps: float = 0.0
    atmo_density: float = 0.0
    heading_deg: float = 0.0

    has_power: bool = False
    power: dict[str, bool] = field(default_factory=dict)
    # IFCS Availability map: key -> (enabled, active)
    ifcs: dict[str, tuple[bool, bool]] = field(default_factory=dict)
    light_amp: bool = False

    has_annunciators: bool = False
    annunciators: dict[str, str] = field(default_factory=dict)

    has_master_mode: bool = False
    master_mode: str = "UNSPECIFIED"  # NAVIGATION, SCM, STEALTH
    master_mode_spooled: bool = True

    has_quantum: bool = False
    qt_state: str = "UNSPECIFIED"  # OFF, IDLE, ALIGNING, TRAVELING, COOLDOWN
    qt_spool_ratio: float = 0.0
    qt_calibration_ratio: float = 0.0
    qt_destination: str = ""
    qt_eta_seconds: Optional[float] = None
    qt_remaining_m: Optional[float] = None

    # WeaponsFrame
    has_weapons: bool = False
    weapon_preset_name: str = ""
    gimbals_locked: bool = False
    staggered_fire: bool = False
    use_lag_pips: bool = False
    use_single_pips: bool = False
    use_fading_pips: bool = False
    precision_lines: bool = False
    magnified_ui: bool = False
    decoy_count: int = 0
    noise_count: int = 0
    weapons_ready_count: int = 0
    weapons_total_count: int = 0

    # TurretFrame
    has_turret: bool = False
    turret_light_amp: bool = False

    # Authoritative action list from game
    triggerable_actions: list[tuple[str, str, bool]] = field(default_factory=list)

    @property
    def is_live(self) -> bool:
        return self.connection_state == "CONNECTED" and not self.is_stale

    @property
    def context_role(self) -> str:
        """Compute StarDeck-style player context for automatic page switching."""
        if not self.is_live:
            return "offline"
        if self.game_state != "IN_GAME" or not self.has_actor:
            return "menu"
        if self.locomotion == "SEATED":
            if self.operator_mode == "MINING":
                return "mining"
            if self.operator_mode == "SALVAGE":
                return "salvage"
            if self.operator_mode == "SCANNING":
                return "scanning"
            if self.crew_role == "PILOT":
                return "pilot"
            if self.crew_role == "GUNNER":
                return "gunner"
            if self.crew_role == "CREW":
                return "crew"
            return "pilot" if self.has_vehicle else "crew"
        if self.locomotion == "EVA":
            return "eva"
        return "on_foot"


# ---------------------------------------------------------------------------
# Formatting helpers (aligned with StarDeck fields.toml & TelemetryViewer)
# ---------------------------------------------------------------------------


def format_sc_speed(speed_kmh: float) -> str:
    """Format speed in km/h with SI suffixes for Quantum Travel velocities."""
    if not math.isfinite(speed_kmh):
        return "—"
    v = abs(speed_kmh)
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}G"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 10_000:
        return f"{v / 1_000:.1f}k"
    return f"{v:.0f}"


def format_sc_altitude(alt_m: Optional[float]) -> str:
    """Format altitude in meters; returns '—' in space (>= 1,000,000m or None)."""
    if alt_m is None or not math.isfinite(alt_m) or abs(alt_m) >= SPACE_ALTITUDE_SENTINEL:
        return "—"
    if abs(alt_m) >= 10_000:
        return f"{alt_m / 1000.0:.0f}k"
    return f"{alt_m:.0f}m"


def format_sc_distance(meters: Optional[float]) -> str:
    """Format distance in HUD units (m / km / Mm / Gm)."""
    if meters is None or not math.isfinite(meters):
        return "—"
    v = max(0.0, meters)
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}Gm"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}Mm"
    if v >= 1_000:
        return f"{v / 1_000:.1f}km"
    return f"{v:.0f}m"


def format_sc_duration(seconds: Optional[float]) -> str:
    """Format countdown seconds as m:ss or h:mm:ss."""
    if seconds is None or not math.isfinite(seconds):
        return ""
    total = max(0, int(math.ceil(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def format_sc_uec(uec: int) -> str:
    """Format aUEC compactly for a 90x90 tile."""
    av = abs(uec)
    sign = "-" if uec < 0 else ""
    if av >= 1_000_000_000:
        return f"{sign}{av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}{av / 1_000_000:.2f}M"
    if av >= 10_000:
        return f"{sign}{av / 1_000:.1f}k"
    return f"{uec:,}"


def _short_enum_name(enum_name: str, prefix: str) -> str:
    if enum_name.startswith(prefix):
        return enum_name[len(prefix):]
    return enum_name


def _gauge_pct(gauge_msg: Any, default: float = 0.0) -> float:
    cur = float(getattr(gauge_msg, "current", 0.0))
    mx = float(getattr(gauge_msg, "max", 0.0))
    if mx > 0.0:
        return max(0.0, min(100.0, (cur / mx) * 100.0))
    if 0.0 <= cur <= 1.0:
        return cur * 100.0
    if cur > 0.0:
        return min(100.0, cur)
    return default


def eval_sc_gauge(snap: SCTelemetrySnapshot, gauge_id: str) -> dict[str, Any]:
    """Evaluate a Star Citizen 5.0 gauge/readout tile into renderable fields."""
    gid = str(gauge_id or "speed").strip().lower()
    default_title, _icon, default_accent = SC_GAUGE_DEFS.get(gid, (gid.upper()[:10], "chart", "#00E5FF"))

    if snap.connection_state == "AUTH_REQUIRED":
        return {
            "title": default_title,
            "value": "AUTH",
            "subtitle": "NEED PASS",
            "accent": "#FFB300",
            "fill_ratio": 0.0,
            "active": False,
        }
    if snap.connection_state == "OFFLINE" or snap.connection_state == "DISABLED":
        return {
            "title": default_title,
            "value": "OFFLINE",
            "subtitle": "SC 5.0",
            "accent": "#5A6577",
            "fill_ratio": 0.0,
            "active": False,
        }
    if snap.is_stale or snap.connection_state == "STALE":
        return {
            "title": default_title,
            "value": "STALE",
            "subtitle": "NO DATA",
            "accent": "#887744",
            "fill_ratio": 0.0,
            "active": False,
        }

    # Game-level gauges (always available when connected, even in menu)
    if gid == "game_status":
        state_lbl = {"FRONT_END": "MENU", "LOADING": "LOADING", "IN_GAME": "IN GAME"}.get(
            snap.game_state, "LIVE"
        )
        sub = snap.shard_name[:12] if snap.shard_name else (snap.game_mode[:12] or "SC 5.0")
        return {
            "title": "SC 5.0",
            "value": state_lbl,
            "subtitle": sub,
            "accent": "#00FF66" if snap.game_state == "IN_GAME" else "#00E5FF",
            "fill_ratio": 1.0 if snap.game_state == "IN_GAME" else 0.4,
            "active": snap.game_state == "IN_GAME",
        }
    if gid == "fps":
        if not snap.debug_enabled:
            return {
                "title": "SC FPS",
                "value": "DBG OFF",
                "subtitle": "ENABLE DBG",
                "accent": "#8A94A6",
                "fill_ratio": 0.0,
                "active": False,
            }
        accent = "#FF3355" if snap.fps < 30 else "#FFB300" if snap.fps < 55 else "#00FF66"
        return {
            "title": "SC FPS",
            "value": f"{snap.fps:.0f}",
            "subtitle": f"{snap.frame_time_ms:.1f}ms",
            "accent": accent,
            "fill_ratio": min(1.0, snap.fps / 120.0),
            "active": True,
        }
    if gid == "server_fps":
        if not snap.debug_enabled or snap.server_fps is None:
            return {
                "title": "SRV FPS",
                "value": "DBG OFF" if not snap.debug_enabled else "—",
                "subtitle": "SERVER",
                "accent": "#8A94A6",
                "fill_ratio": 0.0,
                "active": False,
            }
        sfps = snap.server_fps
        accent = "#FF3355" if sfps < 8 else "#FFB300" if sfps < 18 else "#00E5FF"
        sub = f"{snap.ping_ms:.0f}ms" if snap.ping_ms is not None else "SRV"
        return {
            "title": "SRV FPS",
            "value": f"{sfps:.1f}",
            "subtitle": sub,
            "accent": accent,
            "fill_ratio": min(1.0, sfps / 30.0),
            "active": True,
        }
    if gid == "vram":
        if not snap.debug_enabled or snap.vram_used_mb is None or not snap.vram_budget_mb:
            return {
                "title": "SC VRAM",
                "value": "DBG OFF" if not snap.debug_enabled else "—",
                "subtitle": "VRAM",
                "accent": "#8A94A6",
                "fill_ratio": 0.0,
                "active": False,
            }
        ratio = min(1.0, snap.vram_used_mb / max(1, snap.vram_budget_mb))
        accent = "#FF3355" if ratio >= 0.92 else "#FFB300" if ratio >= 0.8 else "#76B900"
        return {
            "title": "SC VRAM",
            "value": f"{snap.vram_used_mb / 1024:.1f}G",
            "subtitle": f"/ {snap.vram_budget_mb / 1024:.1f}G",
            "accent": accent,
            "fill_ratio": ratio,
            "active": True,
        }

    # Actor-level gauges
    if gid in ("health", "oxygen", "hunger", "thirst", "heart_rate", "body_temp", "crimestat", "uec", "pilot", "location", "jurisdiction", "ext_temp", "gravity", "mission"):
        if not snap.has_actor:
            return {"title": default_title, "value": "—", "subtitle": "NO ACTOR", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}
        if gid == "health":
            pct = snap.health_pct
            accent = "#FF2244" if pct <= 25 else "#FFB300" if pct <= 55 else "#00FF66"
            return {"title": "Health", "value": f"{pct:.0f}%", "subtitle": "DEAD" if snap.is_dead else "DOWN" if snap.is_downed else "VITALS", "accent": accent, "fill_ratio": pct / 100.0, "active": pct <= 55}
        if gid == "oxygen":
            pct = snap.oxygen_pct
            accent = "#FF2244" if pct <= 25 else "#FFB300" if pct <= 50 else "#00E5FF"
            return {"title": "Oxygen", "value": f"{pct:.0f}%", "subtitle": "O2 SAT", "accent": accent, "fill_ratio": pct / 100.0, "active": pct <= 50}
        if gid == "hunger":
            pct = snap.hunger_pct
            accent = "#FF3355" if pct <= 20 else "#FFB300" if pct <= 45 else "#00FF66"
            return {"title": "Hunger", "value": f"{pct:.0f}%", "subtitle": "FOOD", "accent": accent, "fill_ratio": pct / 100.0, "active": pct <= 45}
        if gid == "thirst":
            pct = snap.thirst_pct
            accent = "#FF3355" if pct <= 20 else "#FFB300" if pct <= 45 else "#40C4FF"
            return {"title": "Thirst", "value": f"{pct:.0f}%", "subtitle": "WATER", "accent": accent, "fill_ratio": pct / 100.0, "active": pct <= 45}
        if gid == "heart_rate":
            hr = snap.heart_rate
            accent = "#FF3355" if hr >= 145 else "#FFB300" if hr >= 115 else "#00FF66"
            return {"title": "Heart", "value": f"{hr:.0f}", "subtitle": "BPM", "accent": accent, "fill_ratio": min(1.0, hr / 180.0), "active": hr >= 115}
        if gid == "body_temp":
            tc = snap.body_temp_c
            accent = "#FF3355" if (tc >= 39.5 or tc <= 34.5) else "#00FF66"
            return {"title": "Body", "value": f"{tc:.1f}°C", "subtitle": "TEMP", "accent": accent, "fill_ratio": max(0.0, min(1.0, (tc - 30.0) / 14.0)), "active": False}
        if gid == "crimestat":
            cs = snap.crime_stat
            accent = "#FF1744" if cs >= 3 else "#FFB300" if cs >= 1 else "#00FF66"
            return {"title": "CrimeStat", "value": f"CS {cs}", "subtitle": "WANTED" if cs > 0 else "CLEAN", "accent": accent, "fill_ratio": min(1.0, cs / 5.0), "active": cs > 0}
        if gid == "uec":
            return {"title": "aUEC", "value": format_sc_uec(snap.uec_balance), "subtitle": "WALLET", "accent": "#00FF66", "fill_ratio": 1.0, "active": False}
        if gid == "pilot":
            name = snap.player_name or "PILOT"
            sub = f"CS {snap.crime_stat}" if snap.crime_stat > 0 else snap.locomotion.replace("_", " ")
            return {"title": name[:12], "value": sub, "subtitle": snap.crew_role if snap.locomotion == "SEATED" else "ACTOR", "accent": "#FF3355" if snap.crime_stat > 0 else "#00E5FF", "fill_ratio": 1.0, "active": snap.crime_stat > 0}
        if gid == "location":
            loc = snap.location_short or "DEEP SPACE"
            sub = "ARMISTICE" if snap.armistice_zone else (snap.jurisdiction[:12] or "UNMONITORED")
            return {"title": "Location", "value": loc[:12], "subtitle": sub, "accent": "#00FF66" if snap.armistice_zone else "#00D2FF", "fill_ratio": 1.0, "active": snap.armistice_zone}
        if gid == "jurisdiction":
            jur = snap.jurisdiction or "NONE"
            return {"title": "Law", "value": jur[:12], "subtitle": "SAFE ZONE" if snap.armistice_zone else "COMBAT OK", "accent": "#00FF66" if snap.armistice_zone else "#FFB300", "fill_ratio": 1.0, "active": False}
        if gid == "ext_temp":
            atmo = "BREATHE" if snap.breathable_atmo else "VACUUM"
            return {"title": "Env", "value": f"{snap.ext_temp_c:.0f}°C", "subtitle": atmo, "accent": "#00FF66" if snap.breathable_atmo else "#FF6E40", "fill_ratio": 0.5, "active": not snap.breathable_atmo}
        if gid == "gravity":
            return {"title": "Gravity", "value": f"{snap.gravity:.2f}G", "subtitle": "ZERO-G" if snap.gravity < 0.05 else "SURFACE", "accent": "#B388FF", "fill_ratio": min(1.0, snap.gravity / 2.0), "active": False}
        if gid == "mission":
            if not snap.has_contract:
                return {"title": "Mission", "value": "NONE", "subtitle": "NO TRACKED", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}
            prog = f"{snap.contract_done}/{snap.contract_total}" if snap.contract_total > 0 else "ACTIVE"
            if snap.contract_ends_at_ms and snap.game_time_unix_ms:
                rem_s = (snap.contract_ends_at_ms - snap.game_time_unix_ms) / 1000.0
                sub = format_sc_duration(rem_s) or prog
            else:
                sub = prog
            return {"title": snap.contract_title[:12] or "Mission", "value": prog, "subtitle": sub, "accent": "#FFD740", "fill_ratio": snap.contract_done / max(1, snap.contract_total), "active": True}

    # Vehicle-level gauges
    if not snap.has_vehicle:
        return {"title": default_title, "value": "—", "subtitle": "NO SHIP", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}

    if gid == "speed":
        val = format_sc_speed(snap.speed_kmh)
        sub = "KM/H"
        return {"title": "Speed", "value": val, "subtitle": sub, "accent": "#00E5FF", "fill_ratio": min(1.0, abs(snap.speed_kmh) / 1200.0), "active": snap.speed_kmh > 1.0}
    if gid == "altitude":
        return {"title": "Alt", "value": format_sc_altitude(snap.altitude_m), "subtitle": "MSL", "accent": "#40C4FF", "fill_ratio": 0.5 if snap.altitude_m is not None else 0.0, "active": snap.altitude_m is not None}
    if gid == "radar_alt":
        return {"title": "R-Alt", "value": format_sc_altitude(snap.radar_alt_m), "subtitle": "AGL", "accent": "#FF6E40" if snap.radar_alt_m < 50 else "#00D2FF", "fill_ratio": 0.5, "active": snap.radar_alt_m < 50}
    if gid == "vsi":
        vsi = 0.0 if abs(snap.vsi_mps) < 0.05 else snap.vsi_mps
        return {"title": "VSI", "value": f"{vsi:+.1f}", "subtitle": "M/S", "accent": "#FF6E40" if vsi < -20 else "#00E5FF", "fill_ratio": min(1.0, abs(vsi) / 100.0), "active": abs(vsi) >= 0.5}
    if gid == "heading":
        return {"title": "HDG", "value": f"{snap.heading_deg:03.0f}°", "subtitle": "COMPASS", "accent": "#00FF66", "fill_ratio": (snap.heading_deg % 360.0) / 360.0, "active": False}
    if gid == "atmo_density":
        return {"title": "Atmo", "value": f"{snap.atmo_density:.2f}", "subtitle": "KG/M3", "accent": "#40C4FF", "fill_ratio": min(1.0, snap.atmo_density / 1.5), "active": snap.atmo_density > 0.01}
    if gid == "g_meter":
        cur = snap.g_current if snap.g_current is not None else 0.0
        pk = snap.g_max if snap.g_max is not None else 0.0
        accent = "#FF2244" if abs(cur) >= 7.0 else "#FFB300" if abs(cur) >= 4.0 else "#00E5FF"
        return {"title": "G-Force", "value": f"{cur:.1f}G", "subtitle": f"PK {pk:.1f}G", "accent": accent, "fill_ratio": min(1.0, abs(cur) / 10.0), "active": abs(cur) >= 4.0}
    if gid == "boost":
        pct = snap.boost_reserves * 100.0
        if snap.boost_critical:
            accent = "#FF2244"
            sub = "CRITICAL"
        elif snap.boost_engaged:
            accent = "#FF6E40"
            sub = f"OUT {snap.boost_output * 100:.0f}%"
        else:
            accent = "#FFB300" if pct < 30 else "#00E5FF"
            sub = "RESERVE"
        return {"title": "Boost", "value": f"{pct:.0f}%", "subtitle": sub, "accent": accent, "fill_ratio": snap.boost_reserves, "active": snap.boost_engaged or snap.boost_critical}
    if gid == "shields":
        if snap.shield_level is None:
            return {"title": "Shields", "value": "NONE", "subtitle": "NO SHLD", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}
        pct = snap.shield_level * 100.0
        accent = "#FF2244" if pct <= 25 else "#FFB300" if pct <= 55 else "#00E5FF"
        sub = f"{len(snap.shield_faces)}F" if snap.shield_faces else "SHIELD"
        return {"title": "Shields", "value": f"{pct:.0f}%", "subtitle": sub, "accent": accent, "fill_ratio": snap.shield_level, "active": pct <= 55}
    if gid == "hull":
        if snap.hull_health is None:
            return {"title": "Hull", "value": "—", "subtitle": "HULL", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}
        pct = snap.hull_health * 100.0
        accent = "#FF2244" if pct <= 30 else "#FFB300" if pct <= 65 else "#00FF66"
        return {"title": "Hull", "value": f"{pct:.0f}%", "subtitle": "INTEGRITY", "accent": accent, "fill_ratio": snap.hull_health, "active": pct <= 65}
    if gid == "h2_fuel":
        pct = snap.h2_fuel * 100.0
        accent = "#FF2244" if pct <= 20 else "#FFB300" if pct <= 50 else "#00FF66"
        return {"title": "H2 Fuel", "value": f"{pct:.0f}%", "subtitle": "HYDROGEN", "accent": accent, "fill_ratio": snap.h2_fuel, "active": pct <= 20}
    if gid == "qt_fuel":
        if snap.qt_fuel is None:
            return {"title": "QT Fuel", "value": "NONE", "subtitle": "NO QDRV", "accent": "#5A6577", "fill_ratio": 0.0, "active": False}
        pct = snap.qt_fuel * 100.0
        accent = "#FF2244" if pct <= 20 else "#FFB300" if pct <= 50 else "#00D2FF"
        return {"title": "QT Fuel", "value": f"{pct:.0f}%", "subtitle": "QUANTUM", "accent": accent, "fill_ratio": snap.qt_fuel, "active": pct <= 20}
    if gid == "ship_name":
        return {"title": "Ship", "value": (snap.vehicle_name or "SHIP")[:12], "subtitle": "LANDED" if snap.is_landed else "AIRBORNE", "accent": "#00FF66" if snap.is_landed else "#00D2FF", "fill_ratio": 1.0, "active": True}
    if gid == "countermeasures":
        return {"title": "CMs", "value": f"D{snap.decoy_count} N{snap.noise_count}", "subtitle": "DEC / NSE", "accent": "#FFB300", "fill_ratio": 1.0 if (snap.decoy_count + snap.noise_count) > 0 else 0.0, "active": snap.decoy_count == 0}

    return {"title": default_title, "value": "—", "subtitle": "SC 5.0", "accent": default_accent, "fill_ratio": 0.0, "active": False}


def eval_sc_toggle(snap: SCTelemetrySnapshot, toggle_id: str) -> dict[str, Any]:
    """Evaluate a Star Citizen 5.0 state-toggle tile (mirrored state + trigger action)."""
    tid = str(toggle_id or "gear").strip().lower()
    label, action_name, _icon, default_accent = SC_STATE_TOGGLES.get(tid, (tid.upper()[:10], "", "ship", "#00E5FF"))

    if not snap.is_live:
        return {
            "title": label,
            "state_text": "STALE" if snap.is_stale else "OFFLINE",
            "active": False,
            "available": False,
            "accent": "#5A6577",
            "action_name": action_name,
        }
    if not snap.has_vehicle:
        return {
            "title": label,
            "state_text": "N/A",
            "active": False,
            "available": False,
            "accent": "#5A6577",
            "action_name": action_name,
        }

    # Mechanical deployment states
    if tid in ("gear", "vtol", "transform"):
        st = {"gear": snap.gear_state, "vtol": snap.vtol_state, "transform": snap.transform_state}[tid]
        if st == "UNSPECIFIED":
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        active = st in ("DEPLOYED", "DEPLOYING")
        short = {"DEPLOYED": "DOWN" if tid == "gear" else "ON", "RETRACTED": "UP" if tid == "gear" else "OFF", "DEPLOYING": "MOVING", "RETRACTING": "MOVING"}.get(st, st[:8])
        accent = "#FFB300" if st in ("DEPLOYING", "RETRACTING") else (default_accent if active else "#6E7B8B")
        return {"title": label, "state_text": short, "active": active, "available": True, "accent": accent, "action_name": action_name}

    if tid == "lights":
        return {"title": label, "state_text": "ON" if snap.lights_enabled else "OFF", "active": snap.lights_enabled, "available": True, "accent": "#FFD740" if snap.lights_enabled else "#6E7B8B", "action_name": action_name}
    if tid == "doors_open":
        if not snap.has_doors:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        is_open = snap.doors_open == "OPENED"
        return {"title": label, "state_text": "OPEN" if is_open else "CLOSED", "active": is_open, "available": True, "accent": "#FFB300" if is_open else "#00FF66", "action_name": action_name}
    if tid == "doors_lock":
        if not snap.has_doors:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        is_locked = snap.doors_locked == "LOCKED"
        return {"title": label, "state_text": "LOCKED" if is_locked else "UNLOCK", "active": is_locked, "available": True, "accent": "#00FF66" if is_locked else "#FFB300", "action_name": action_name}

    # Power toggles
    power_map = {"power": "powerplants", "engines": "engines", "shields": "shield_generators", "weapons": "weapons"}
    if tid in power_map:
        if not snap.has_power:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        on = bool(snap.power.get(power_map[tid], False))
        return {"title": label, "state_text": "ON" if on else "OFF", "active": on, "available": True, "accent": default_accent if on else "#FF5252", "action_name": action_name}

    # IFCS Availability tri-states
    if tid in snap.ifcs:
        enabled, active = snap.ifcs[tid]
        if not enabled:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        if tid == "coupled":
            text = "CPLD" if active else "DECPL"
            accent = "#00E5FF" if active else "#FFB300"
        else:
            text = "ON" if active else "OFF"
            accent = default_accent if active else "#6E7B8B"
        return {"title": label, "state_text": text, "active": active, "available": True, "accent": accent, "action_name": action_name}

    if tid == "light_amp":
        on = snap.turret_light_amp if snap.has_turret else snap.light_amp
        return {"title": label, "state_text": "ON" if on else "OFF", "active": on, "available": True, "accent": "#00FF66" if on else "#6E7B8B", "action_name": action_name}

    # Weapons settings toggles
    if tid in ("gimbals", "staggered_fire", "lead_lag"):
        if not snap.has_weapons:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        if tid == "gimbals":
            on = not snap.gimbals_locked
            return {"title": label, "state_text": "AUTO" if on else "FIXED", "active": on, "available": True, "accent": "#00FF66" if on else "#FFB300", "action_name": action_name}
        if tid == "staggered_fire":
            return {"title": label, "state_text": "STAGGER" if snap.staggered_fire else "SYNC", "active": snap.staggered_fire, "available": True, "accent": "#FF6E40" if snap.staggered_fire else "#6E7B8B", "action_name": action_name}
        if tid == "lead_lag":
            return {"title": label, "state_text": "LAG" if snap.use_lag_pips else "LEAD", "active": snap.use_lag_pips, "available": True, "accent": "#FFB300", "action_name": action_name}

    if tid == "master_mode":
        if not snap.has_master_mode:
            return {"title": label, "state_text": "N/A", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        mm = {"NAVIGATION": "NAV", "SCM": "SCM", "STEALTH": "STLTH"}.get(snap.master_mode, snap.master_mode[:6])
        if not snap.master_mode_spooled:
            mm = f"{mm}..."
        accent = "#00D2FF" if snap.master_mode == "NAVIGATION" else "#FF5252" if snap.master_mode == "SCM" else "#B388FF"
        return {"title": "Master", "state_text": mm, "active": True, "available": True, "accent": accent, "action_name": action_name}

    if tid == "quantum":
        if not snap.has_quantum:
            return {"title": label, "state_text": "NONE", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}
        qst = snap.qt_state
        if qst == "TRAVELING":
            sub = format_sc_duration(snap.qt_eta_seconds) or "JUMPING"
            accent = "#00D2FF"
        elif qst == "ALIGNING":
            pct = int(round(min(snap.qt_spool_ratio, snap.qt_calibration_ratio) * 100))
            sub = f"ALIGN {pct}%"
            accent = "#FFB300"
        elif qst == "COOLDOWN":
            sub = "COOLING"
            accent = "#FF6E40"
        elif qst == "IDLE":
            sub = "READY"
            accent = "#00FF66"
        else:
            sub = "OFF"
            accent = "#6E7B8B"
        return {"title": "Quantum", "state_text": sub, "active": qst in ("ALIGNING", "TRAVELING"), "available": True, "accent": accent, "action_name": action_name}

    if tid == "operator_mode":
        om = snap.operator_mode
        short = {
            "FLIGHT": "FLIGHT",
            "COMBAT": "GUNS",
            "TURRET": "TURRET",
            "MISSILE": "MISSILE",
            "SCANNING": "SCAN",
            "MINING": "MINING",
            "QUANTUM_NAVIGATION": "QUANTUM",
            "REFUEL": "REFUEL",
            "SALVAGE": "SALVAGE",
            "INACTIVE": "IDLE",
        }.get(om, om[:7])
        return {"title": "Op Mode", "state_text": short, "active": om not in ("UNSPECIFIED", "INACTIVE"), "available": True, "accent": "#00E5FF", "action_name": action_name}

    return {"title": label, "state_text": "—", "active": False, "available": False, "accent": "#5A6577", "action_name": action_name}


def eval_sc_annunciator(snap: SCTelemetrySnapshot, ann_id: str) -> dict[str, Any]:
    """Evaluate a Star Citizen 5.0 ship warning annunciator lamp."""
    aid = str(ann_id or "summary").strip().lower()
    label, _long = SC_ANNUNCIATOR_DEFS.get(aid, (aid.upper()[:6], aid.upper()))

    if not snap.is_live or not snap.has_vehicle or not snap.has_annunciators:
        return {
            "title": label,
            "state_text": "OFFLINE" if not snap.is_live else "—",
            "severity": "off",
            "flashing": False,
            "accent": "#5A6577",
        }

    severity_rank = {
        "UNSPECIFIED": 0,
        "OFF": 0,
        "NOMINAL": 1,
        "MINOR_ON": 2,
        "MINOR_FLASHING": 3,
        "MAJOR_ON": 4,
        "MAJOR_FLASHING": 5,
    }

    if aid == "summary":
        worst_name = "OK"
        worst_state = "NOMINAL"
        worst_rank = 1
        for k, st in snap.annunciators.items():
            r = severity_rank.get(st, 0)
            if r > worst_rank:
                worst_rank = r
                worst_state = st
                worst_name = k.upper()
        state = worst_state
        label = worst_name if worst_rank >= 2 else "WARN"
    else:
        state = snap.annunciators.get(aid, "UNSPECIFIED")

    if state in ("MAJOR_FLASHING", "MAJOR_ON"):
        return {
            "title": label,
            "state_text": "ALERT!" if state == "MAJOR_FLASHING" else "FAULT",
            "severity": "major",
            "flashing": state == "MAJOR_FLASHING",
            "accent": "#FF1744",
        }
    if state in ("MINOR_FLASHING", "MINOR_ON"):
        return {
            "title": label,
            "state_text": "CAUT!" if state == "MINOR_FLASHING" else "CAUT",
            "severity": "minor",
            "flashing": state == "MINOR_FLASHING",
            "accent": "#FFB300",
        }
    if state == "NOMINAL":
        return {"title": label, "state_text": "OK", "severity": "nominal", "flashing": False, "accent": "#00FF66"}
    return {"title": label, "state_text": "OFF", "severity": "off", "flashing": False, "accent": "#5A6577"}


class SCTelemetryClient:
    """Thread-safe Star Citizen 5.0 gRPC telemetry stream & action client."""

    def __init__(
        self,
        enabled: bool = True,
        host: str = DEFAULT_SC_HOST,
        port: int = DEFAULT_SC_PORT,
        passphrase: str = "",
    ) -> None:
        self.enabled = bool(enabled)
        self.host = str(host or DEFAULT_SC_HOST).strip() or DEFAULT_SC_HOST
        self.port = int(port or DEFAULT_SC_PORT)
        self._explicit_passphrase = str(passphrase or "").strip()

        self._lock = threading.RLock()
        self.snapshot = SCTelemetrySnapshot(
            connection_state="DISABLED" if not self.enabled else "OFFLINE",
            triggerable_actions=[(a, c, h) for a, c, h, _lbl in SC_BUILTIN_ACTIONS],
        )

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._wakeup = threading.Event()
        self._active_channel: Any = None
        self._active_stream: Any = None
        self._active_stub: Any = None
        self._active_metadata: list[tuple[str, str]] = []
        self._last_context_role: str = "offline"
        self._last_emitted_conn_state: str = self.snapshot.connection_state

        # Callbacks
        self.on_state_changed: Optional[Callable[[SCTelemetrySnapshot], None]] = None
        self.on_game_event: Optional[Callable[[str, SCTelemetrySnapshot], None]] = None
        self.on_context_changed: Optional[Callable[[str, SCTelemetrySnapshot], None]] = None

    def configure(
        self,
        enabled: bool,
        host: str = DEFAULT_SC_HOST,
        port: int = DEFAULT_SC_PORT,
        passphrase: str = "",
    ) -> None:
        """Update connection settings and trigger an immediate reconnect."""
        with self._lock:
            self.enabled = bool(enabled)
            self.host = str(host or DEFAULT_SC_HOST).strip() or DEFAULT_SC_HOST
            self.port = max(1, min(65535, int(port or DEFAULT_SC_PORT)))
            self._explicit_passphrase = str(passphrase or "").strip()
            if not self.enabled:
                self.snapshot.connection_state = "DISABLED"
                self.snapshot.last_error = ""
                self.snapshot.is_stale = False
        self._abort_active_stream()
        self._wakeup.set()
        self._notify_state_changed()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._wakeup.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="LinuxDeckSCTelemetry", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._wakeup.set()
        self._abort_active_stream()
        if self._thread and self._thread.is_alive():
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=1.0)

    def _abort_active_stream(self) -> None:
        stream = self._active_stream
        chan = self._active_channel
        self._active_stream = None
        self._active_stub = None
        self._active_channel = None
        if stream is not None:
            try:
                stream.cancel()
            except Exception:
                pass
        if chan is not None:
            try:
                chan.close()
            except Exception:
                pass

    def _resolve_passphrase(self) -> tuple[Optional[str], str, Optional[str]]:
        """Resolve explicit, env, or auto-discovered passphrase. Never logs secrets."""
        if self._explicit_passphrase:
            cleaned, err = validate_passphrase(self._explicit_passphrase)
            return cleaned, "manual", err
        env_pw = os.environ.get("SC_TELEMETRY_PASSPHRASE", "").strip()
        if env_pw:
            cleaned, err = validate_passphrase(env_pw)
            return cleaned, "env", err
        discovered, source = discover_sc_passphrase()
        if discovered:
            return discovered, source, None
        return None, "", None

    def _set_connection_state(self, state: str, error: str = "", source: Optional[str] = None) -> None:
        with self._lock:
            changed = (
                self.snapshot.connection_state != state
                or self.snapshot.last_error != error
                or (source is not None and self.snapshot.passphrase_source != source)
            )
            self.snapshot.connection_state = state
            self.snapshot.last_error = error
            if source is not None:
                self.snapshot.passphrase_source = source
            if state != "CONNECTED":
                self.snapshot.is_stale = state == "STALE"
        if changed:
            self._notify_state_changed()

    def _notify_state_changed(self) -> None:
        if self.on_state_changed:
            try:
                self.on_state_changed(self.snapshot)
            except Exception:
                pass

    def check_stale(self, now_mono: Optional[float] = None) -> bool:
        """Mark connected stream stale if no new sequence has arrived for STALE_TIMEOUT_SEC."""
        ts = time.monotonic() if now_mono is None else now_mono
        changed = False
        with self._lock:
            if (
                self.snapshot.connection_state == "CONNECTED"
                and self.snapshot.last_frame_mono > 0.0
                and (ts - self.snapshot.last_frame_mono) >= STALE_TIMEOUT_SEC
            ):
                if not self.snapshot.is_stale:
                    self.snapshot.is_stale = True
                    self.snapshot.connection_state = "STALE"
                    changed = True
        if changed:
            self._notify_state_changed()
        return self.snapshot.is_stale

    def apply_frame(self, resp: Any, now_mono: Optional[float] = None) -> list[str]:
        """Apply a `TelemetryStreamResponse` protobuf message to `self.snapshot`.

        Returns a list of discrete `GameEvent` short names (e.g. `["ACTOR_DEAD"]`).
        """
        ts = time.monotonic() if now_mono is None else now_mono
        emitted_events: list[str] = []
        new_context: Optional[str] = None

        with self._lock:
            s = self.snapshot
            s.connection_state = "CONNECTED"
            s.last_error = ""

            if resp.HasField("header"):
                seq = int(resp.header.sequence)
                if seq != s.sequence or s.last_frame_mono == 0.0:
                    s.sequence = seq
                    s.last_frame_mono = ts
                    s.is_stale = False
                s.game_time_unix_ms = int(resp.header.game_time_unix_ms)
            else:
                s.last_frame_mono = ts
                s.is_stale = False

            # GameFrame
            if resp.HasField("game"):
                g = resp.game
                s.game_state = _short_enum_name(types_pb2.GameState.Name(g.state), "GAME_STATE_") if types_pb2 else str(g.state)
                s.menu_open = bool(g.menu_open)
                s.game_mode = str(g.game_mode or "")
                if g.HasField("debug"):
                    d = g.debug
                    s.debug_enabled = True
                    s.fps = float(d.fps)
                    s.frame_time_ms = float(d.frame_time_ms)
                    s.main_thread_ms = float(d.main_thread_ms)
                    s.render_thread_ms = float(d.render_thread_ms)
                    s.gpu_ms = float(d.gpu_ms) if d.HasField("gpu_ms") else None
                    if d.HasField("vram"):
                        s.vram_used_mb = int(d.vram.used_mb)
                        s.vram_budget_mb = int(d.vram.budget_mb)
                    else:
                        s.vram_used_mb = None
                        s.vram_budget_mb = None
                    if d.HasField("network"):
                        s.ping_ms = float(d.network.ping_ms)
                        s.packet_loss_pct = float(d.network.packet_loss_percent)
                    else:
                        s.ping_ms = None
                        s.packet_loss_pct = None
                    s.server_fps = float(d.server.fps) if d.HasField("server") else None
                    s.shard_id = str(d.shard_id) if d.HasField("shard_id") else ""
                    s.shard_name = str(d.shard_name) if d.HasField("shard_name") else ""
                else:
                    s.debug_enabled = False

            # EventsFrame
            if resp.HasField("events"):
                for ev in resp.events.events:
                    ev_name = _short_enum_name(
                        types_pb2.GameEvent.GameEventType.Name(ev.type),
                        "GAME_EVENT_TYPE_",
                    ) if types_pb2 else str(ev.type)
                    if ev_name == "ACTOR_DEAD":
                        s.is_dead = True
                        s.is_downed = False
                    elif ev_name == "ACTOR_DOWNED":
                        s.is_downed = True
                    elif ev_name in ("ACTOR_RESPAWN", "ACTOR_SPAWN"):
                        s.is_dead = False
                        s.is_downed = False
                    emitted_events.append(ev_name)

            # ActorFrame
            if resp.HasField("actor"):
                a = resp.actor
                s.has_actor = True
                if a.HasField("vitals"):
                    v = a.vitals
                    if v.HasField("health"):
                        s.health_pct = _gauge_pct(v.health, 100.0)
                    if v.HasField("oxygen"):
                        s.oxygen_pct = _gauge_pct(v.oxygen, 100.0)
                    if v.HasField("hunger"):
                        s.hunger_pct = _gauge_pct(v.hunger, 100.0)
                    if v.HasField("thirst"):
                        s.thirst_pct = _gauge_pct(v.thirst, 100.0)
                    if v.HasField("body_temperature"):
                        s.body_temp_c = float(v.body_temperature.current)
                    s.heart_rate = float(v.heart_rate)
                    s.gravity = float(v.gravity)
                    s.pressure = float(v.pressure)
                    s.intoxication_level = int(v.intoxication_level)
                if a.HasField("environment"):
                    e = a.environment
                    s.ext_temp_c = float(e.external_temperature)
                    s.ambient_radiation = float(e.ambient_radiation_rate)
                    s.breathable_atmo = bool(e.breathable_atmosphere)
                if a.HasField("state"):
                    st = a.state
                    s.locomotion = _short_enum_name(types_pb2.ActorLocomotionState.Name(st.locomotion), "ACTOR_LOCOMOTION_STATE_") if types_pb2 else str(st.locomotion)
                    s.crew_role = _short_enum_name(types_pb2.ActorCrewRole.Name(st.crew_role), "ACTOR_CREW_ROLE_") if types_pb2 else str(st.crew_role)
                    s.seat_name = str(st.seat_name or "")
                    s.uec_balance = int(st.uec_balance)
                    s.crime_stat = int(st.crime_stat)
                    s.player_name = str(st.player_name or "")
                    if st.HasField("operator_mode"):
                        s.operator_mode = _short_enum_name(types_pb2.ActorOperatorMode.Name(st.operator_mode), "ACTOR_OPERATOR_MODE_") if types_pb2 else str(st.operator_mode)
                    else:
                        s.operator_mode = "UNSPECIFIED"
                    if st.HasField("location"):
                        loc = st.location
                        s.location_hierarchy = [str(item.display_name or item.id) for item in loc.hierarchy if (item.display_name or item.id)]
                        s.location_short = s.location_hierarchy[-1] if s.location_hierarchy else ""
                        s.jurisdiction = str(loc.jurisdiction.display_name or loc.jurisdiction.id) if loc.HasField("jurisdiction") else ""
                        s.armistice_zone = bool(loc.armistice_zone)
                    else:
                        s.location_hierarchy = []
                        s.location_short = ""
                        s.jurisdiction = ""
                        s.armistice_zone = False
                    if st.HasField("tracked_contract"):
                        tc = st.tracked_contract
                        s.has_contract = True
                        rev = int(tc.revision)
                        if tc.HasField("details"):
                            det = tc.details
                            s.contract_revision = rev
                            s.contract_title = str(det.title or "")
                            s.contract_giver = str(det.giver_name or "")
                            s.contract_objective = str(det.current_objective.text) if det.HasField("current_objective") else ""
                            s.contract_done = int(det.objectives_completed)
                            s.contract_total = int(det.objectives_total)
                            s.contract_ends_at_ms = int(det.ends_at_unix_ms) if det.HasField("ends_at_unix_ms") else None
                        elif rev != s.contract_revision:
                            s.contract_revision = rev
                    else:
                        s.has_contract = False
                        s.contract_title = ""
                        s.contract_objective = ""
                        s.contract_done = 0
                        s.contract_total = 0
                        s.contract_ends_at_ms = None
            else:
                s.has_actor = False

            # VehicleFrame
            if resp.HasField("vehicle") and resp.vehicle.HasField("state"):
                vs = resp.vehicle.state
                s.has_vehicle = True
                s.vehicle_name = str(vs.name or vs.class_name or "")
                s.vehicle_class = str(vs.class_name or "")
                s.vehicle_manufacturer = str(vs.manufacturer or "")
                s.vehicle_type = _short_enum_name(types_pb2.VehicleType.Name(vs.type), "VEHICLE_TYPE_") if types_pb2 else str(vs.type)
                s.lights_enabled = bool(vs.lights_enabled)
                if vs.HasField("doors"):
                    s.has_doors = True
                    s.doors_open = _short_enum_name(types_pb2.VehicleDoorState.DoorOpenState.Name(vs.doors.open_state), "DOOR_OPEN_STATE_") if types_pb2 else str(vs.doors.open_state)
                    s.doors_locked = _short_enum_name(types_pb2.VehicleDoorState.DoorLockState.Name(vs.doors.lock_state), "DOOR_LOCK_STATE_") if types_pb2 else str(vs.doors.lock_state)
                else:
                    s.has_doors = False
                s.hull_health = float(vs.health) if vs.HasField("health") else None
                if vs.HasField("shields"):
                    s.shield_level = float(vs.shields.level)
                    s.shield_faces = [float(f) for f in vs.shields.faces]
                else:
                    s.shield_level = None
                    s.shield_faces = []
                if vs.HasField("power"):
                    p = vs.power
                    s.has_power = True
                    s.power = {
                        "powerplants": bool(p.powerplants),
                        "engines": bool(p.engines),
                        "weapons": bool(p.weapons),
                        "coolers": bool(p.coolers),
                        "life_support": bool(p.life_support),
                        "gravity_generators": bool(p.gravity_generators),
                        "sensors": bool(p.sensors),
                        "shield_generators": bool(p.shield_generators),
                        "shield_emitters": bool(p.shield_emitters),
                    }
                else:
                    s.has_power = False
                if vs.HasField("annunciators"):
                    an = vs.annunciators
                    s.has_annunciators = True
                    s.annunciators = {
                        field_name: _short_enum_name(
                            types_pb2.VehicleAnnunciator.AnnunciatorState.Name(getattr(an, field_name)),
                            "ANNUNCIATOR_STATE_",
                        )
                        if types_pb2
                        else str(getattr(an, field_name))
                        for field_name in ("pwr", "wpn", "thr", "shld", "cool", "qdrv", "radr", "prox", "hit", "misl")
                    }
                else:
                    s.has_annunciators = False
                if vs.HasField("master_mode"):
                    s.has_master_mode = True
                    s.master_mode = _short_enum_name(types_pb2.VehicleMasterMode.Name(vs.master_mode.mode), "VEHICLE_MASTER_MODE_") if types_pb2 else str(vs.master_mode.mode)
                    s.master_mode_spooled = bool(vs.master_mode.spooled)
                else:
                    s.has_master_mode = False
                if vs.HasField("quantum_travel"):
                    qt = vs.quantum_travel
                    s.has_quantum = True
                    s.qt_state = _short_enum_name(types_pb2.QuantumTravelState.Name(qt.state), "QUANTUM_TRAVEL_STATE_") if types_pb2 else str(qt.state)
                    s.qt_spool_ratio = float(qt.spool_ratio)
                    s.qt_calibration_ratio = float(qt.calibration_ratio)
                    s.qt_destination = str(qt.destination.display_name or qt.destination.id) if qt.HasField("destination") else ""
                    s.qt_eta_seconds = float(qt.eta_seconds) if qt.HasField("eta_seconds") else None
                    s.qt_remaining_m = float(qt.remaining_distance_m) if qt.HasField("remaining_distance_m") else None
                else:
                    s.has_quantum = False
                if vs.HasField("flight"):
                    fl = vs.flight
                    if fl.HasField("state"):
                        fs = fl.state
                        s.is_landed = bool(fs.is_landed)
                        s.gear_state = _short_enum_name(types_pb2.VehicleComponentDeploymentState.Name(fs.gear), "VEHICLE_COMPONENT_DEPLOYMENT_STATE_") if (fs.HasField("gear") and types_pb2) else "UNSPECIFIED"
                        s.vtol_state = _short_enum_name(types_pb2.VehicleComponentDeploymentState.Name(fs.vtol), "VEHICLE_COMPONENT_DEPLOYMENT_STATE_") if (fs.HasField("vtol") and types_pb2) else "UNSPECIFIED"
                        s.transform_state = _short_enum_name(types_pb2.VehicleComponentDeploymentState.Name(fs.transformation), "VEHICLE_COMPONENT_DEPLOYMENT_STATE_") if (fs.HasField("transformation") and types_pb2) else "UNSPECIFIED"
                    if fl.HasField("settings"):
                        fset = fl.settings
                        s.ifcs = {
                            "coupled": (bool(fset.ifcs_coupled.enabled), bool(fset.ifcs_coupled.active)),
                            "esp": (bool(fset.ifcs_esp.enabled), bool(fset.ifcs_esp.active)),
                            "gravity_comp": (bool(fset.ifcs_gravity_compensation.enabled), bool(fset.ifcs_gravity_compensation.active)),
                            "gsafe": (bool(fset.ifcs_g_safe.enabled), bool(fset.ifcs_g_safe.active)),
                            "cruise": (bool(fset.ifcs_cruise_mode.enabled), bool(fset.ifcs_cruise_mode.active)),
                            "speed_limiter": (bool(fset.ifcs_speed_limiter.enabled), bool(fset.ifcs_speed_limiter.active)),
                            "proximity_assist": (bool(fset.ifcs_proximity_assist.enabled), bool(fset.ifcs_proximity_assist.active)),
                            "stability": (bool(fset.ifcs_stability.enabled), bool(fset.ifcs_stability.active)),
                            "ifcs_core": (bool(fset.ifcs_core.enabled), bool(fset.ifcs_core.active)),
                            "wind_comp": (bool(fset.ifcs_wind_compensation.enabled), bool(fset.ifcs_wind_compensation.active)),
                        }
                        s.light_amp = bool(fset.flight_light_amplification)
                    if fl.HasField("instruments"):
                        inst = fl.instruments
                        s.speed_mps = float(inst.speed)
                        s.speed_kmh = s.speed_mps * 3.6
                        s.h2_fuel = max(0.0, min(1.0, float(inst.hydrogen_fuel)))
                        s.qt_fuel = max(0.0, min(1.0, float(inst.quantum_fuel))) if inst.HasField("quantum_fuel") else None
                        if inst.HasField("g_meter"):
                            s.g_current = float(inst.g_meter.current)
                            s.g_max = float(inst.g_meter.max)
                        else:
                            s.g_current = None
                            s.g_max = None
                        if inst.HasField("boost"):
                            s.boost_engaged = bool(inst.boost.engaged)
                            s.boost_output = max(0.0, min(1.0, float(inst.boost.output)))
                            s.boost_reserves = max(0.0, min(1.0, float(inst.boost.reserves)))
                            s.boost_critical = bool(inst.boost.critical)
                        s.altitude_m = float(inst.altitude) if inst.HasField("altitude") else None
                        s.radar_alt_m = float(inst.radar_altitude)
                        s.vsi_mps = float(inst.vertical_speed_indicator)
                        s.atmo_density = float(inst.atmospheric_density)
                        s.heading_deg = float(inst.heading)
            else:
                s.has_vehicle = False

            # WeaponsFrame
            if resp.HasField("weapons"):
                w = resp.weapons
                s.has_weapons = True
                s.weapon_preset_name = str(w.preset_name or "")
                if w.HasField("settings"):
                    ws = w.settings
                    s.gimbals_locked = bool(ws.gimbals_locked)
                    s.staggered_fire = bool(ws.staggered_fire)
                    s.use_lag_pips = bool(ws.use_lag_pips)
                    s.use_single_pips = bool(ws.use_single_pips)
                    s.use_fading_pips = bool(ws.use_fading_pips)
                    s.precision_lines = bool(ws.precision_lines)
                    s.magnified_ui = bool(ws.magnified_ui)
                s.weapons_total_count = len(w.weapons)
                s.weapons_ready_count = sum(1 for item in w.weapons if item.ready_to_fire)
                decoy = 0
                noise = 0
                for cm in w.countermeasures:
                    cm_type = types_pb2.Countermeasures.CountermeasureType.Name(cm.type) if types_pb2 else ""
                    if "DECOY" in cm_type:
                        decoy += int(cm.amount)
                    elif "NOISE" in cm_type:
                        noise += int(cm.amount)
                s.decoy_count = decoy
                s.noise_count = noise
            else:
                s.has_weapons = False

            # TurretFrame
            if resp.HasField("turret"):
                s.has_turret = True
                s.turret_light_amp = bool(resp.turret.light_amplification)
            else:
                s.has_turret = False

            ctx = s.context_role
            if ctx != self._last_context_role:
                self._last_context_role = ctx
                new_context = ctx

        for ev_name in emitted_events:
            if self.on_game_event:
                try:
                    self.on_game_event(ev_name, self.snapshot)
                except Exception:
                    pass

        if new_context is not None and self.on_context_changed:
            try:
                self.on_context_changed(new_context, self.snapshot)
            except Exception:
                pass

        return emitted_events

    def trigger_action(self, action_name: str, hold_ms: int = 0) -> tuple[bool, str]:
        """Trigger a Star Citizen 5.0 game action via gRPC `TriggerGameAction`."""
        name = str(action_name or "").strip()
        if not name:
            return False, "No action name specified"
        if not GRPC_AVAILABLE or api_pb2 is None:
            return False, "grpcio is not installed"

        stub = self._active_stub
        metadata = list(self._active_metadata)
        if stub is None:
            return False, "Star Citizen 5.0 telemetry is not connected"

        try:
            clamped_hold = max(0, min(10000, int(hold_ms or 0)))
            if clamped_hold > 0:
                req = api_pb2.TriggerGameActionRequest(action_name=name, hold_ms=clamped_hold)
            else:
                req = api_pb2.TriggerGameActionRequest(action_name=name)
            resp = stub.TriggerGameAction(req, metadata=metadata, timeout=1.5)
            status_name = _short_enum_name(
                api_pb2.TriggerGameActionStatus.Name(resp.status),
                "TRIGGER_GAME_ACTION_STATUS_",
            )
            ok = status_name == "OK"
            detail = f"{status_name}: {resp.message}" if resp.message else status_name
            return ok, detail
        except Exception as exc:
            code = getattr(exc, "code", lambda: None)()
            if code is not None:
                return False, f"gRPC {code.name}"
            return False, str(exc)

    def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            if not self.enabled:
                self._set_connection_state("DISABLED", "")
                self._wakeup.wait(timeout=1.0)
                self._wakeup.clear()
                continue

            if not GRPC_AVAILABLE:
                self._set_connection_state("OFFLINE", "grpcio not installed")
                self._wakeup.wait(timeout=5.0)
                self._wakeup.clear()
                continue

            pw, pw_source, pw_err = self._resolve_passphrase()
            if pw_err:
                self._set_connection_state("AUTH_REQUIRED", pw_err, source=pw_source)
                self._wakeup.wait(timeout=4.0)
                self._wakeup.clear()
                continue

            metadata = [("authorization", f"Bearer {pw}")] if pw else []
            target = f"{self.host}:{self.port}"
            self._set_connection_state("CONNECTING", "", source=pw_source)

            channel = None
            try:
                channel = grpc.insecure_channel(
                    target,
                    options=[
                        ("grpc.keepalive_time_ms", 15000),
                        ("grpc.keepalive_timeout_ms", 5000),
                        ("grpc.keepalive_permit_without_calls", 1),
                    ],
                )
                stub = api_pb2_grpc.GameTelemetryServiceStub(channel)
                self._active_channel = channel
                self._active_stub = stub
                self._active_metadata = metadata

                # Probe ListTriggerableActions first (also validates passphrase and populates action list)
                actions_resp = stub.ListTriggerableActions(
                    api_pb2.ListTriggerableActionsRequest(),
                    metadata=metadata,
                    timeout=3.0,
                )
                discovered_actions = [
                    (str(a.action_name), str(a.category), bool(a.holdable))
                    for a in actions_resp.actions
                ]
                with self._lock:
                    if discovered_actions:
                        self.snapshot.triggerable_actions = discovered_actions
                    self.snapshot.connection_state = "CONNECTED"
                    self.snapshot.last_error = ""
                    self.snapshot.is_stale = False
                backoff = 1.0
                self._notify_state_changed()

                # Open streaming telemetry
                stream = stub.TelemetryStream(
                    api_pb2.TelemetryStreamRequest(),
                    metadata=metadata,
                )
                self._active_stream = stream
                last_notify = 0.0
                for frame in stream:
                    if not self._running or not self.enabled:
                        break
                    self.apply_frame(frame)
                    now = time.monotonic()
                    if (now - last_notify) >= 0.08:
                        last_notify = now
                        self._notify_state_changed()

                if self._running and self.enabled:
                    self._set_connection_state("OFFLINE", "Stream closed")

            except Exception as exc:
                code = getattr(exc, "code", lambda: None)()
                code_name = code.name if code is not None else ""
                if code_name == "UNAUTHENTICATED":
                    self._set_connection_state(
                        "AUTH_REQUIRED",
                        "Wrong or missing passphrase (Options > Comms, FOIP, VR & Head Tracking)",
                        source=pw_source,
                    )
                    # Avoid hammering the game with bad passphrases (avoids RESOURCE_EXHAUSTED)
                    self._wakeup.wait(timeout=6.0)
                    self._wakeup.clear()
                elif code_name == "RESOURCE_EXHAUSTED":
                    self._set_connection_state("RATE_LIMITED", "Rate limited — waiting...", source=pw_source)
                    self._wakeup.wait(timeout=2.5)
                    self._wakeup.clear()
                else:
                    self._set_connection_state("OFFLINE", "", source=pw_source)
                    self._wakeup.wait(timeout=backoff)
                    self._wakeup.clear()
                    backoff = min(6.0, backoff * 1.5)
            finally:
                self._abort_active_stream()
                if channel is not None:
                    try:
                        channel.close()
                    except Exception:
                        pass
