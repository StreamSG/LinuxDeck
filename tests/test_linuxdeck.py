import struct
import threading
import time
import unittest
from PIL import Image

from linuxdeck.driver import (
    LoupedeckDriver,
    image_to_rgb565_le,
    CMD_BUTTON,
    CMD_ENCODER,
    CMD_TOUCH_MOVE,
    CMD_TOUCH_END,
)
from linuxdeck.renderer import render_key_tile, render_strip_slot
from linuxdeck.autodiscover import discover_system_environment
from linuxdeck.config import create_default_profile
from linuxdeck.integrations.audio import PipeWireController, AudioEndpoint
from linuxdeck.integrations.system_actions import format_keybind_badge, parse_keybind_combo


class TestLinuxDeckDriverProtocol(unittest.TestCase):
    def test_rgb565_le_color_packing(self):
        # Pure Red (255, 0, 0) -> R5=31 (0xF800) -> LE bytes: 0x00, 0xF8
        red_img = Image.new("RGB", (1, 1), (255, 0, 0))
        self.assertEqual(image_to_rgb565_le(red_img), b"\x00\xf8")

        # Pure Green (0, 255, 0) -> G6=63 (0x07E0) -> LE bytes: 0xE0, 0x07
        green_img = Image.new("RGB", (1, 1), (0, 255, 0))
        self.assertEqual(image_to_rgb565_le(green_img), b"\xe0\x07")

        # Pure Blue (0, 0, 255) -> B5=31 (0x001F) -> LE bytes: 0x1F, 0x00
        blue_img = Image.new("RGB", (1, 1), (0, 0, 255))
        self.assertEqual(image_to_rgb565_le(blue_img), b"\x1f\x00")

        # Pure White (255, 255, 255) -> 0xFFFF -> LE bytes: 0xFF, 0xFF
        white_img = Image.new("RGB", (1, 1), (255, 255, 255))
        self.assertEqual(image_to_rgb565_le(white_img), b"\xff\xff")

    def test_websocket_frame_wrapping(self):
        # Short payload (<= 125 bytes) uses 6-byte header
        short_payload = b"\x04\x09\x01\x08"
        wrapped_short = LoupedeckDriver._wrap_ws_frame(short_payload)
        self.assertEqual(wrapped_short[:2], bytes([0x82, 0x80 | len(short_payload)]))
        self.assertEqual(wrapped_short[2:6], b"\x00\x00\x00\x00")
        self.assertEqual(wrapped_short[6:], short_payload)

        # Extended payload (> 125 bytes) uses 14-byte 64-bit length header
        long_payload = b"\xaa" * 200
        wrapped_long = LoupedeckDriver._wrap_ws_frame(long_payload)
        self.assertEqual(wrapped_long[:2], b"\x82\xff")
        self.assertEqual(struct.unpack(">Q", wrapped_long[2:10])[0], 200)
        self.assertEqual(wrapped_long[10:14], b"\x00\x00\x00\x00")
        self.assertEqual(wrapped_long[14:], long_payload)

    def test_event_parsing_and_coalesced_dispatch(self):
        drv = LoupedeckDriver()
        drv._running = True
        dispatch_thread = threading.Thread(target=drv._dispatch_loop, daemon=True)
        dispatch_thread.start()

        buttons = []
        dial_rotations = []
        touches = []

        drv.on_button = lambda idx, pressed: buttons.append((idx, pressed))
        drv.on_dial_rotate = lambda idx, delta: dial_rotations.append((idx, delta))
        drv.on_touch = lambda ev: touches.append((ev.phase, ev.region, ev.key_index))

        try:
            # 1. Physical button 0 (wire id 0x07) press (0x00)
            drv._parse_packet_fast(bytes([5, CMD_BUTTON, 1, 0x07, 0x00]))
            # 2. Rapid dial 0 (wire id 0x01) ticks: +1, +1, +1 -> should coalesce or sum to +3
            for i in range(3):
                drv._parse_packet_fast(bytes([5, CMD_ENCODER, i + 2, 0x01, 0x01]))
            # 3. Touch start & end on Key 0 (x=100, y=45 -> center col 0, row 0 -> key 0)
            drv._parse_packet_fast(bytes([9, CMD_TOUCH_MOVE, 10]) + struct.pack("!BHHB", 0, 100, 45, 1))
            drv._parse_packet_fast(bytes([9, CMD_TOUCH_END, 11]) + struct.pack("!BHHB", 0, 100, 45, 1))

            time.sleep(0.05)

            self.assertEqual(buttons, [(0, True)])
            total_dial_delta = sum(d[1] for d in dial_rotations if d[0] == 0)
            self.assertEqual(total_dial_delta, 3)
            self.assertEqual(touches[0], ("start", "center", 0))
            self.assertEqual(touches[1], ("end", "center", 0))
        finally:
            drv._running = False
            drv._event_queue.put(None)
            dispatch_thread.join(timeout=1.0)


class TestRendererAndAutoDiscovery(unittest.TestCase):
    def test_tile_and_strip_dimensions(self):
        tile = render_key_tile(
            title="MIC MUTE",
            subtitle="UNMUTED",
            icon="mic",
            accent_color="#00FF66",
            active=True,
            progress=0.75,
            badge="LIVE",
        )
        self.assertEqual(tile.size, (90, 90))
        self.assertEqual(len(image_to_rgb565_le(tile)), 90 * 90 * 2)

        strip = render_strip_slot(
            label="MASTER",
            value_text="80%",
            level=0.8,
            muted=False,
            accent_color="#00FF66",
        )
        self.assertEqual(strip.size, (60, 90))
        self.assertEqual(len(image_to_rgb565_le(strip)), 60 * 90 * 2)

    def test_autodiscovery_and_default_profile(self):
        env = discover_system_environment()
        self.assertTrue(bool(env.cpu_title))
        self.assertTrue(bool(env.gpu_title))
        self.assertTrue(bool(env.primary_sink_title))
        self.assertTrue(bool(env.primary_mic_title))

        profile = create_default_profile()
        self.assertEqual(len(profile.pages), 5)
        self.assertEqual(profile.pages[4].name, "Star Citizen")
        self.assertEqual(len(profile.dials), 6)
        self.assertEqual(len(profile.buttons), 8)
        self.assertEqual(profile.buttons[0].action_type, "page_cycle")
        self.assertEqual(profile.buttons[5].action_type, "page")
        self.assertEqual(profile.buttons[5].param, "4")
        self.assertEqual(profile.buttons[6].action_type, "obs_stream")
        self.assertEqual(profile.buttons[7].action_type, "obs_record")
        for page in profile.pages:
            self.assertEqual(len(page.keys), 12)

    def test_keybind_parsing_and_formatting(self):
        codes_f1, hold_f1 = parse_keybind_combo("F1")
        self.assertEqual(codes_f1, [59])
        self.assertLess(hold_f1, 0.1)

        codes_visor, _ = parse_keybind_combo("LAlt+X")
        self.assertEqual(codes_visor, [56, 45])
        self.assertEqual(format_keybind_badge("LAlt+X"), "ALT+X")
        self.assertEqual(format_keybind_badge("LBracket"), "[")
        self.assertEqual(format_keybind_badge("RBracket"), "]")
        self.assertEqual(format_keybind_badge("KP3"), "NP3")

        for ic in ("ship", "starmap", "mobiglas", "comms", "visor", "check", "close", "star", "keybind"):
            tile = render_key_tile(title="Test", subtitle="KEY", icon=ic, accent_color="#00D2FF", badge="KEY")
            self.assertEqual(tile.size, (90, 90))

    def test_smart_audio_category_matching(self):
        pw = PipeWireController()
        pw.app_streams = {
            "vesktop": AudioEndpoint(
                id="42",
                kind="app",
                name="vesktop.bin",
                description="Vesktop Voice",
                volume=0.85,
                muted=False,
            ),
            "firefox": AudioEndpoint(
                id="43",
                kind="app",
                name="Firefox",
                description="Firefox Audio",
                volume=0.65,
                muted=False,
            ),
        }
        chat_ep = pw.resolve_target("app:chat")
        self.assertIsNotNone(chat_ep)
        self.assertEqual(chat_ep.id, "42")
        self.assertAlmostEqual(chat_ep.volume, 0.85)

        browser_ep = pw.resolve_target("app:browser")
        self.assertIsNotNone(browser_ep)
        self.assertEqual(browser_ep.id, "43")
        self.assertAlmostEqual(browser_ep.volume, 0.65)

    def test_obs_stream_and_record_red_breathing_led(self):
        from linuxdeck.controller import StreamControllerEngine

        engine = StreamControllerEngine(profile=create_default_profile())
        engine.obs.streaming = True
        engine.obs.recording = True

        # At t=0.0 (trough of cosine breathing wave): deep ember red (35, 0, 4)
        engine.update_button_leds(force=False, now=0.0)
        self.assertEqual(engine.last_button_leds[6], (35, 0, 4))
        self.assertEqual(engine.last_button_leds[7], (35, 0, 4))

        # At t=0.8 (half of 1.6s period, peak of cosine wave): bright crimson red (255, 10, 20)
        engine.update_button_leds(force=False, now=0.8)
        self.assertEqual(engine.last_button_leds[6], (255, 10, 20))
        self.assertEqual(engine.last_button_leds[7], (255, 10, 20))

    def test_obs_stream_double_tap_confirmation(self):
        from linuxdeck.controller import StreamControllerEngine

        engine = StreamControllerEngine(profile=create_default_profile())
        toggled_count = 0

        def fake_toggle_stream():
            nonlocal toggled_count
            toggled_count += 1
            engine.obs.streaming = not engine.obs.streaming

        engine.obs.toggle_stream = fake_toggle_stream

        # 1st tap at t=10.0 arms confirmation without toggling stream
        engine._execute_button_or_key_action("obs_stream", "", now=10.0)
        self.assertEqual(toggled_count, 0)
        self.assertTrue(engine.is_obs_stream_confirm_pending(now=10.2))

        # Button 6 flashes warning amber at peak of 0.25s period (t=10.125)
        engine.update_button_leds(force=False, now=10.125)
        self.assertEqual(engine.last_button_leds[6], (255, 185, 0))

        # 2nd tap at t=10.5 confirms and goes live
        engine._execute_button_or_key_action("obs_stream", "", now=10.5)
        self.assertEqual(toggled_count, 1)
        self.assertTrue(engine.obs.streaming)
        self.assertFalse(engine.is_obs_stream_confirm_pending(now=10.6))

        # 1st tap while live at t=20.0 arms "Cut Live?" confirmation without cutting yet
        engine._execute_button_or_key_action("obs_stream", "", now=20.0)
        self.assertEqual(toggled_count, 1)
        self.assertTrue(engine.obs.streaming)
        self.assertTrue(engine.is_obs_stream_confirm_pending(now=21.0))

        # Letting 3.5s expire (at t=24.0) cancels confirmation without cutting live
        self.assertFalse(engine.is_obs_stream_confirm_pending(now=24.0))
        self.assertEqual(toggled_count, 1)
        self.assertTrue(engine.obs.streaming)

    def test_obs_auto_launch_on_go_live(self):
        from linuxdeck.integrations.obs import OBSController

        obs = OBSController()
        obs.connected = False
        launched = []
        requests_sent = []

        obs.is_obs_process_running = lambda: False
        obs.launch_obs = lambda: launched.append(True)

        # Simulate initial ToggleStream failing because OBS is closed, then WebSocket coming online
        connect_calls = 0

        def fake_ensure_connected(force=False):
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls >= 3:
                obs.connected = True
                return True
            return False

        def fake_request(req_type, req_data=None, force_connect=False):
            if not fake_ensure_connected(force=force_connect):
                return None
            requests_sent.append(req_type)
            return {"outputActive": True}

        obs._ensure_connected = fake_ensure_connected
        obs.request = fake_request

        res = obs.toggle_stream(auto_launch=True)
        self.assertTrue(res)
        self.assertEqual(len(launched), 1)

        # Wait briefly for background wait-and-start worker to detect connection and send StartStream
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not obs.streaming:
            time.sleep(0.05)

        self.assertTrue(obs.streaming)
        self.assertIn("StartStream", requests_sent)

    def test_easyeffects_auto_launch_when_idle(self):
        from linuxdeck.controller import StreamControllerEngine
        from linuxdeck.config import DialConfig

        engine = StreamControllerEngine(profile=create_default_profile())
        # Simulate EasyEffects not running (no easyeffects_sink or easyeffects_source in PipeWire)
        engine.audio.sinks = {}
        engine.audio.sources = {}
        engine.profile.dials[2] = DialConfig("EASYFX", "#FFB300", "audio", "easyeffects_sink", 4)

        launched = []
        engine.audio.is_easyeffects_process_running = lambda: False
        engine.audio._spawn_easyeffects_process = lambda: launched.append(True)
        engine.audio.refresh = lambda force=False: None

        # Pressing Dial 2 (EASYFX) while IDLE should launch EasyEffects
        engine._on_hw_dial_press(2, True)
        self.assertEqual(len(launched), 1)

        # Pressing an audio_mute button targeting easyeffects_source while IDLE should also launch EasyEffects
        engine.audio.starting_easyeffects = False
        engine._execute_button_or_key_action("audio_mute", "easyeffects_source")
        self.assertEqual(len(launched), 2)

    def test_starstream_death_animation_and_side_strips(self):
        from linuxdeck.controller import StreamControllerEngine

        engine = StreamControllerEngine(profile=create_default_profile())
        self.assertFalse(engine.is_sc_death_alert_active())

        # Trigger death with custom title and vehicle
        engine.trigger_sc_death_effect(
            title="FATAL IMPACT",
            subtitle="COLLISION",
            vehicle="F8C LIGHTNING",
        )
        self.assertTrue(engine.is_sc_death_alert_active())
        self.assertEqual(engine._sc_death_vehicle, "F8C LIGHTNING")

        # Key tiles should render death telemetry
        tile_0 = engine._build_key_tile_image(0, engine.profile.pages[0].keys[0])
        self.assertEqual(tile_0.size, (90, 90))
        tile_1 = engine._build_key_tile_image(1, engine.profile.pages[0].keys[1])
        self.assertEqual(tile_1.size, (90, 90))

        # Side strips should render emergency status (Hull Breach, Signal Lost, Bio 0 BPM, etc.)
        strip_0 = engine._build_strip_slot_image(0, engine.profile.dials[0])
        self.assertEqual(strip_0.size, (60, 90))
        strip_5 = engine._build_strip_slot_image(5, engine.profile.dials[5])
        self.assertEqual(strip_5.size, (60, 90))

        # Physical buttons should flash crimson hazard
        engine.update_button_leds(force=True, now=10.0)
        self.assertGreater(engine.last_button_leds[0][0], 25)

        # Pressing a button or key dismisses the death alert
        engine._on_hw_button(0, True)
        self.assertFalse(engine.is_sc_death_alert_active())

    def test_starstream_prompt_auto_page_switching_and_highlighting(self):
        from linuxdeck.controller import StreamControllerEngine

        engine = StreamControllerEngine(profile=create_default_profile())
        sc_page = engine.find_star_citizen_page_index()

        # Start on Page 0 (OBS)
        engine.set_page(0)
        self.assertEqual(engine.current_page_index, 0)

        # 1. Party invite prompt -> auto-switches to Star Citizen page
        engine.trigger_sc_prompt_alert({
            "kind": "party_invite",
            "title": "PARTY INVITE",
            "subtitle": "From Chikamuro",
            "sender": "Chikamuro",
        })
        self.assertEqual(engine.current_page_index, sc_page)
        self.assertEqual(engine._sc_pre_prompt_page, 0)

        # Key 4 (Accept [) and Key 5 (Decline ]) should be highlighted
        sc_keys = engine.profile.pages[sc_page].keys
        k_accept = engine._build_key_tile_image(4, sc_keys[4])
        k_decline = engine._build_key_tile_image(5, sc_keys[5])
        self.assertEqual(k_accept.size, (90, 90))
        self.assertEqual(k_decline.size, (90, 90))

        # Physical buttons 3 & 4 pulse emerald and crimson
        engine.update_button_leds(force=True, now=10.0)
        self.assertGreater(engine.last_button_leds[3][1], engine.last_button_leds[3][0])
        self.assertGreater(engine.last_button_leds[4][0], engine.last_button_leds[4][1])

        # Pressing physical button 3 accepts the prompt and restores previous page (Page 0)
        notified = []
        engine._notify_starstream_action = lambda p: notified.append(p)
        engine._on_hw_button(3, True)
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0].get("response"), "accepted")
        self.assertIsNone(engine._sc_active_prompt)
        self.assertEqual(engine.current_page_index, 0)

        # 2. Wallet payment request -> auto-switches and formats amount
        engine.set_page(1)  # Audio page
        engine.trigger_sc_prompt_alert({
            "kind": "transfer_request",
            "title": "WALLET PAYMENT REQ",
            "subtitle": "Chikamuro • 50,000 aUEC",
            "sender": "Chikamuro",
            "amount": "50,000",
        })
        self.assertEqual(engine.current_page_index, sc_page)
        self.assertEqual(engine._sc_pre_prompt_page, 1)

        # Declining via keybind [RBracket] sends decline notification and restores Page 1
        engine._execute_button_or_key_action("keybind", "RBracket")
        self.assertEqual(len(notified), 2)
        self.assertEqual(notified[1].get("response"), "declined")
        self.assertIsNone(engine._sc_active_prompt)
        self.assertEqual(engine.current_page_index, 1)

    def test_passive_red_glow_on_black_buttons_when_live_or_recording(self):
        from linuxdeck.controller import StreamControllerEngine
        from linuxdeck.config import ButtonConfig, KeyConfig

        engine = StreamControllerEngine(profile=create_default_profile())
        # Configure button 2 as a black button (#000000)
        engine.profile.buttons[2] = ButtonConfig("Black Button", "#000000", "command", "true")

        # When offline: button 2 is pure black (0, 0, 0)
        engine.obs.streaming = False
        engine.obs.recording = False
        engine.update_button_leds(force=True, now=0.0)
        self.assertEqual(engine.last_button_leds[2], (0, 0, 0))

        # When streaming is active: button 2 breathes with passive red glow
        engine.obs.streaming = True
        # At t=0.0 (trough of cosine wave): dark wine ember red
        engine.update_button_leds(force=True, now=0.0)
        self.assertEqual(engine.last_button_leds[2], (18, 1, 3))

        # At t=0.8 (peak of 1.6s wave): glowing breathing red
        engine.update_button_leds(force=True, now=0.8)
        self.assertEqual(engine.last_button_leds[2], (95, 8, 14))

        # Key tiles with black accent color also render with passive glow
        k_black = KeyConfig("Black Tile", "lock", "#000000", "command", "true")
        tile_img = engine._build_key_tile_image(0, k_black)
        self.assertEqual(tile_img.size, (90, 90))

    def test_single_instance_ipc_server_signaling(self):
        import os
        import tempfile
        from linuxdeck.__main__ import _signal_existing_instance, _start_ipc_server

        triggered = threading.Event()
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = os.path.join(tmpdir, "test-linuxdeck.sock")
            srv = _start_ipc_server(sock_path, lambda: triggered.set())
            self.assertIsNotNone(srv)
            try:
                ok = _signal_existing_instance(sock_path, b"SHOW\n")
                self.assertTrue(ok)
                self.assertTrue(triggered.wait(timeout=1.0))
            finally:
                srv.close()

    def test_star_citizen_mobiglas_live_auec_and_ticker_scrolling(self):
        from linuxdeck.controller import StreamControllerEngine
        from linuxdeck.renderer import is_tile_text_overflowing, render_key_tile

        engine = StreamControllerEngine(profile=create_default_profile())
        sc_page = engine.find_star_citizen_page_index()
        engine.set_page(sc_page)

        # Verify mobiGlas key shows live aUEC even when session_auec is 0
        engine.sc_state = {
            "player_handle": "StreamSG",
            "ship": "Drake Ironclad Assault",
            "ship_owner": "StreamSG",
            "quantum_state": "OPEN SPACE",
            "session_auec": 0,
        }
        sc_keys = engine.profile.pages[sc_page].keys
        mobiglas_img_0 = engine._build_key_tile_image(0, sc_keys[0])
        self.assertEqual(mobiglas_img_0.size, (90, 90))

        # When wallet_auec is set, mobiGlas prioritizes wallet_auec over session_auec and scrolls when overflowing
        engine.sc_state["wallet_auec"] = 18_450_000
        engine.sc_state["session_auec"] = 75_000
        engine.render_all(push_to_hardware=False)
        self.assertTrue(engine._has_overflowing_text)

        # Pressing F1 on the Star Citizen page triggers mobiglas_opened notification to StarStream
        notified = []
        engine._notify_starstream_action = lambda payload: notified.append(payload)
        engine.media.send_keybind_async = lambda param: None
        engine._execute_button_or_key_action("keybind", "F1")
        self.assertIn({"action": "mobiglas_opened"}, notified)

        # Verify that overflowing text produces different scrolled pixel frames at different ticker offsets
        self.assertTrue(is_tile_text_overflowing("Drake Ironclad Assault", "18,450,000 aUEC"))
        frame_a = render_key_tile(
            title="Drake Ironclad Assault",
            subtitle="18,450,000 aUEC",
            icon="mobiglas",
            accent_color="#00E5FF",
            active=True,
            badge="F1",
            ticker_offset=0.0,
        )
        frame_b = render_key_tile(
            title="Drake Ironclad Assault",
            subtitle="18,450,000 aUEC",
            icon="mobiglas",
            accent_color="#00E5FF",
            active=True,
            badge="F1",
            ticker_offset=1.5,
        )
        self.assertNotEqual(frame_a.tobytes(), frame_b.tobytes())

    def test_star_citizen_notification_vibrations_and_prompt_reminders(self):
        from linuxdeck.controller import (
            SC_HAPTIC_COMPLETE,
            SC_HAPTIC_CRIMESTAT,
            SC_HAPTIC_DANGER,
            SC_HAPTIC_PROMPT_ARRIVAL,
            SC_HAPTIC_PROMPT_REMINDER,
            StreamControllerEngine,
        )

        engine = StreamControllerEngine(profile=create_default_profile())
        engine.driver.connected = True
        engine.profile.haptics_enabled = True

        vibrations = []
        engine.driver.vibrate = lambda pattern: vibrations.append(pattern)
        patterns_played = []
        orig_play = engine.play_haptic_pattern

        def spy_play_pattern(pulses):
            patterns_played.append(list(pulses))
            orig_play(pulses)

        engine.play_haptic_pattern = spy_play_pattern

        # 1. Seed initial state snapshot
        now_wall = 1000.0
        engine._process_sc_state_payload({"last_deck_event": {"seq": 5, "type": "prompt_cleared", "ts": now_wall}}, now_wall=now_wall)
        self.assertEqual(engine._sc_last_event_seq, 5)
        self.assertEqual(len(patterns_played), 0)

        # 2. Incoming [ / ] prompt triggers multi-pulse arrival pattern
        prompt_payload = {
            "seq": 6,
            "type": "prompt_shown",
            "kind": "party_invite",
            "title": "PARTY INVITE",
            "subtitle": "From Chikamuro",
            "sender": "Chikamuro",
            "notif_id": "42",
            "ts": now_wall + 1.0,
        }
        engine._process_sc_state_payload(
            {
                "active_prompt": prompt_payload,
                "last_deck_event": prompt_payload,
                "deck_events": [prompt_payload],
            },
            now_wall=now_wall + 1.0,
        )
        self.assertEqual(len(patterns_played), 1)
        self.assertEqual(patterns_played[-1], SC_HAPTIC_PROMPT_ARRIVAL)
        self.assertGreaterEqual(len(vibrations), 1)

        # 3. Periodic reminder vibration fires after reminder interval (3.0s) while prompt is active
        t0 = engine._sc_prompt_last_reminder
        self.assertFalse(engine.check_sc_prompt_reminder(now=t0 + 1.5))
        self.assertEqual(len(patterns_played), 1)

        self.assertTrue(engine.check_sc_prompt_reminder(now=t0 + 3.1))
        self.assertEqual(len(patterns_played), 2)
        self.assertEqual(patterns_played[-1], SC_HAPTIC_PROMPT_REMINDER)

        # Clearing prompt stops periodic reminders
        engine.clear_sc_prompt_alert(restore_page=True)
        self.assertFalse(engine.check_sc_prompt_reminder(now=t0 + 7.0))

        # 4. Batch of major Star Citizen notifications (e.g. auec_awarded + contract_complete in same poll)
        patterns_played.clear()
        ev_auec = {
            "seq": 7,
            "type": "auec_awarded",
            "title": "+45,000 aUEC CREDITED",
            "subtitle": "Session Total: 45,000 aUEC",
            "ts": now_wall + 2.0,
        }
        ev_complete = {
            "seq": 8,
            "type": "contract_complete",
            "title": "OBJECTIVE COMPLETE",
            "subtitle": "Eliminate Pirate Threat // +45,000 aUEC",
            "ts": now_wall + 2.0,
        }
        engine._process_sc_state_payload(
            {
                "last_deck_event": ev_complete,
                "deck_events": [ev_auec, ev_complete],
            },
            now_wall=now_wall + 2.1,
        )
        # Contract complete supersedes duplicate auec_awarded in the same batch
        self.assertEqual(patterns_played, [SC_HAPTIC_COMPLETE])

        # 5. StarStream restart resets sequence to 1 -> LinuxDeck still processes new injury & crimestat alerts
        patterns_played.clear()
        ev_injury = {
            "seq": 1,
            "type": "player_injury",
            "title": "TIER 2 INJURY // CHEST",
            "subtitle": "Moderate Trauma — Tier 2 Treatment",
            "ts": now_wall + 5.0,
        }
        ev_crime = {
            "seq": 2,
            "type": "crimestat_alert",
            "title": "SECURITY ALERT // CRIMESTAT",
            "subtitle": "CrimeStat Rating Increased",
            "ts": now_wall + 5.1,
        }
        engine._process_sc_state_payload(
            {
                "last_deck_event": ev_crime,
                "deck_events": [ev_injury, ev_crime],
            },
            now_wall=now_wall + 5.2,
        )
        self.assertEqual(patterns_played, [SC_HAPTIC_DANGER, SC_HAPTIC_CRIMESTAT])

    def test_custom_hold_durations_and_medcross_icon(self):
        codes_m, hold_m = parse_keybind_combo("Hold2.1:m")
        self.assertEqual(codes_m, [50])
        self.assertAlmostEqual(hold_m, 2.1, places=2)
        self.assertEqual(format_keybind_badge("Hold2.1:m"), "HOLD M")

        codes_bk, hold_bk = parse_keybind_combo("Hold2.3:Backspace")
        self.assertEqual(codes_bk, [14])
        self.assertAlmostEqual(hold_bk, 2.3, places=2)
        self.assertEqual(format_keybind_badge("Hold2.3:Backspace"), "HOLD BKSP")

        codes_def, hold_def = parse_keybind_combo("Hold:B")
        self.assertEqual(codes_def, [48])
        self.assertAlmostEqual(hold_def, 0.65, places=2)

        tile = render_key_tile("CALL BEACON", "HOLD M (2s)", "medcross", "#00FF66", active=True, badge="HOLD M")
        self.assertEqual(tile.size, (90, 90))

    def test_incapacitated_persistent_alert_and_interactive_controls(self):
        from linuxdeck.controller import (
            SC_HAPTIC_DANGER,
            SC_HAPTIC_DEATH,
            SC_HAPTIC_INCAP_REMINDER,
            StreamControllerEngine,
        )

        profile = create_default_profile()
        engine = StreamControllerEngine(profile=profile)
        engine.driver.connected = True
        engine.screen_sleeping = True

        sent_keys: list[str] = []
        starstream_actions: list[dict] = []
        patterns_played: list[list[tuple[int, float]]] = []

        engine.media.send_keybind_async = lambda spec: sent_keys.append(spec)
        engine._notify_starstream_action = lambda payload: starstream_actions.append(dict(payload))
        orig_play = engine.play_haptic_pattern

        def spy_play(pulses):
            patterns_played.append(list(pulses))
            orig_play(pulses)

        engine.play_haptic_pattern = spy_play
        engine.driver.vibrate = lambda w: None

        now_wall = time.time()
        # Initial connect baseline
        engine._process_sc_state_payload({"incapacitated": False, "deck_events": []}, now_wall=now_wall)
        self.assertFalse(engine.is_sc_incapacitated_active())

        # 1. Enter incapacitated state via StarStream event + state
        incap_ev = {
            "seq": 10,
            "type": "incapacitated_started",
            "title": "INCAPACITATED // DOWNED",
            "subtitle": "Hold M for Rescue Beacon",
            "beacon": False,
            "since": now_wall + 1.0,
            "ts": now_wall + 1.0,
        }
        engine._process_sc_state_payload(
            {
                "incapacitated": True,
                "incapacitated_since": now_wall + 1.0,
                "incapacitated_beacon": False,
                "last_deck_event": incap_ev,
                "deck_events": [incap_ev],
            },
            now_wall=now_wall + 1.05,
        )
        self.assertTrue(engine.is_sc_incapacitated_active())
        self.assertFalse(engine.screen_sleeping)
        self.assertEqual(patterns_played[-1], SC_HAPTIC_DANGER)

        # Render full hardware canvas & 8-button crimson/amber LEDs cleanly
        engine.render_all(push_to_hardware=False, force_full=True)
        engine.update_button_leds(force=True, now=100.0)
        for rgb in engine.last_button_leds:
            self.assertEqual(rgb[0], 255)  # Crimson-amber trauma pulse has R=255 on all 8 physical buttons

        # 2. Heartbeat reminder fires every 8.0s while incapacitated
        t_rem = engine._sc_incap_last_reminder
        self.assertFalse(engine.check_sc_incap_reminder(now=t_rem + 4.0))
        self.assertTrue(engine.check_sc_incap_reminder(now=t_rem + 8.1))
        self.assertEqual(patterns_played[-1], SC_HAPTIC_INCAP_REMINDER)

        # 3. Call Rescue Beacon tile (Key 4) holds M for 2.1s and notifies StarStream
        engine._handle_sc_incap_key(4, now=200.0)
        self.assertIn("Hold2.1:m", sent_keys)
        self.assertTrue(engine._sc_incap_beacon)
        self.assertTrue(any(a.get("action") == "incapacitated_beacon" for a in starstream_actions))

        # 4. Regenerate tile (Key 6) requires 2-tap safety confirmation before holding Backspace
        sent_keys.clear()
        starstream_actions.clear()
        engine._handle_sc_incap_key(6, now=210.0)
        self.assertEqual(sent_keys, [])
        self.assertTrue(engine.is_sc_incap_regen_confirm_pending(now=210.5))

        # Second tap within 3.5s executes Hold2.3:Backspace + StarStream notify
        engine._handle_sc_incap_key(6, now=210.5)
        self.assertEqual(sent_keys, ["Hold2.3:Backspace"])
        self.assertFalse(engine.is_sc_incap_regen_confirm_pending(now=210.6))
        self.assertTrue(any(a.get("action") == "incapacitated_regenerate" for a in starstream_actions))

        # 5. Dismiss tile (Key 7) clears Deck alert AND notifies StarStream clear_incapacitated
        starstream_actions.clear()
        engine._handle_sc_incap_key(7, now=212.0)
        self.assertFalse(engine.is_sc_incapacitated_active())
        self.assertTrue(any(a.get("action") == "clear_incapacitated" for a in starstream_actions))

        # Stale poll carrying the exact same incapacitated_since does NOT re-pop the dismissed alert
        engine._process_sc_state_payload(
            {
                "incapacitated": True,
                "incapacitated_since": now_wall + 1.0,
                "incapacitated_beacon": True,
                "deck_events": [incap_ev],
            },
            now_wall=now_wall + 1.5,
        )
        self.assertFalse(engine.is_sc_incapacitated_active())

        # 6. A new downed instance latches again, and auto-clears on wingman revive (incapacitated_cleared) or player_death
        incap_ev2 = {
            "seq": 11,
            "type": "incapacitated_started",
            "since": now_wall + 20.0,
            "ts": now_wall + 20.0,
        }
        engine._process_sc_state_payload(
            {
                "incapacitated": True,
                "incapacitated_since": now_wall + 20.0,
                "last_deck_event": incap_ev2,
                "deck_events": [incap_ev2],
            },
            now_wall=now_wall + 20.1,
        )
        self.assertTrue(engine.is_sc_incapacitated_active())

        revive_ev = {
            "seq": 12,
            "type": "incapacitated_cleared",
            "reason": "hud_revived",
            "ts": now_wall + 25.0,
        }
        engine._process_sc_state_payload(
            {
                "incapacitated": False,
                "incapacitated_since": 0.0,
                "last_deck_event": revive_ev,
                "deck_events": [incap_ev2, revive_ev],
            },
            now_wall=now_wall + 25.1,
        )
        self.assertFalse(engine.is_sc_incapacitated_active())

        # Re-latch and verify player_death transitions cleanly into K.I.A. alert
        engine.trigger_sc_incapacitated_alert(since_wall=now_wall + 30.0)
        self.assertTrue(engine.is_sc_incapacitated_active())
        death_ev = {
            "seq": 13,
            "type": "player_death",
            "title": "K.I.A. // FLATLINE",
            "subtitle": "SIGNAL LOST",
            "ts": now_wall + 31.0,
        }
        engine._process_sc_state_payload(
            {
                "incapacitated": False,
                "last_deck_event": death_ev,
                "deck_events": [death_ev],
            },
            now_wall=now_wall + 31.1,
        )
        self.assertFalse(engine._sc_incapacitated)
        self.assertTrue(engine.is_sc_death_alert_active())
        self.assertEqual(patterns_played[-1], SC_HAPTIC_DEATH)

    def test_circle_button_0_shift_modifier(self):
        from linuxdeck.controller import StreamControllerEngine

        profile = create_default_profile()
        engine = StreamControllerEngine(profile=profile)
        engine.current_page_index = 0

        # Quick tap Button 0 cycles page
        engine._on_hw_button(0, True, now=100.0)
        self.assertTrue(engine.is_shift_modifier_active())
        engine._on_hw_button(0, False, now=100.12)
        self.assertFalse(engine.is_shift_modifier_active())
        self.assertEqual(engine.current_page_index, 1)

        # Hold Button 0 past overlay delay shows Shift overlay
        engine._on_hw_button(0, True, now=101.0)
        self.assertTrue(engine.is_shift_overlay_visible(now=101.3))
        engine.render_all(push_to_hardware=False, force_full=True)
        self.assertEqual(engine.last_screen_image.size, (480, 270))
        engine._on_hw_button(0, False, now=101.5)
        self.assertFalse(engine.is_shift_modifier_active())

    def test_twitch_helpers_and_helix_tracker(self):
        import io
        import json
        import urllib.error
        from unittest.mock import patch
        from linuxdeck.integrations.twitch import (
            TwitchViewerTracker,
            format_viewer_count,
            format_viewers_subtitle,
            normalize_twitch_channel,
        )

        self.assertEqual(normalize_twitch_channel("  @StreamSG "), "streamsg")
        self.assertEqual(normalize_twitch_channel("https://www.twitch.tv/StreamSG?ref=test"), "streamsg")
        self.assertEqual(normalize_twitch_channel("twitch.tv/My_Channel/about"), "my_channel")
        self.assertEqual(normalize_twitch_channel(""), "")

        self.assertEqual(format_viewer_count(0), "0")
        self.assertEqual(format_viewer_count(999), "999")
        self.assertEqual(format_viewer_count(1250), "1,250")
        self.assertEqual(format_viewer_count(12_500), "12.5K")
        self.assertEqual(format_viewer_count(1_200_000), "1.2M")

        self.assertEqual(format_viewers_subtitle(0), "0 VIEWERS")
        self.assertEqual(format_viewers_subtitle(1), "1 VIEWER")
        self.assertEqual(format_viewers_subtitle(42), "42 VIEWERS")
        self.assertEqual(format_viewers_subtitle(1250), "1,250 VW")
        self.assertEqual(format_viewers_subtitle(12_500), "12.5K VW")

        class _MockResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        calls: list[tuple[str, str, str]] = []
        mode = {"step": 0}

        def fake_opener(req, timeout=4.0):
            url = req.full_url
            auth = req.headers.get("Authorization", "")
            calls.append((req.get_method(), url, auth))
            if "id.twitch.tv/oauth2/token" in url:
                if mode["step"] == 4:
                    raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b""))
                tok = "tok_1" if mode["step"] < 2 else "tok_2"
                return _MockResp({"access_token": tok, "expires_in": 3600, "token_type": "bearer"})
            if "api.twitch.tv/helix/streams" in url:
                if mode["step"] == 0:
                    return _MockResp(
                        {
                            "data": [
                                {
                                    "type": "live",
                                    "viewer_count": 42,
                                    "title": "Star Citizen Live",
                                    "game_name": "Star Citizen",
                                }
                            ]
                        }
                    )
                if mode["step"] == 1:
                    return _MockResp({"data": []})
                if mode["step"] == 2:
                    if auth == "Bearer tok_1":
                        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
                    return _MockResp(
                        {
                            "data": [
                                {
                                    "type": "live",
                                    "viewer_count": 88,
                                    "title": "Round 2",
                                    "game_name": "Star Citizen",
                                }
                            ]
                        }
                    )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.dict("os.environ", {}, clear=True):
            tracker = TwitchViewerTracker(
                channel="StreamSG",
                client_id="cid_123",
                client_secret="sec_456",
                http_opener=fake_opener,
            )
            st = tracker.poll_once()
            self.assertTrue(st.configured)
            self.assertTrue(st.live)
            self.assertEqual(st.channel, "streamsg")
            self.assertEqual(st.viewer_count, 42)
            self.assertEqual(st.peak_viewers, 42)
            self.assertEqual(st.viewer_history, [42.0])
            self.assertEqual(st.stream_title, "Star Citizen Live")
            self.assertEqual(st.last_error, "")

            # Offline response resets live state, viewer_count, peak_viewers, and history
            mode["step"] = 1
            st = tracker.poll_once()
            self.assertFalse(st.live)
            self.assertEqual(st.viewer_count, 0)
            self.assertEqual(st.peak_viewers, 0)
            self.assertEqual(st.viewer_history, [])
            self.assertEqual(st.last_error, "")

            # 401 on /helix/streams invalidates cached tok_1, acquires tok_2, and retries once
            mode["step"] = 2
            st = tracker.poll_once()
            self.assertTrue(st.live)
            self.assertEqual(st.viewer_count, 88)
            self.assertEqual(st.last_error, "")
            self.assertIn(("POST", "https://id.twitch.tv/oauth2/token", ""), calls[2:])

            # Invalid credentials (403 on token) surfaces AUTH ERR cleanly
            mode["step"] = 4
            tracker.configure("StreamSG", "bad_id", "bad_sec")
            st = tracker.poll_once()
            self.assertFalse(st.live)
            self.assertEqual(st.viewer_count, 0)
            self.assertEqual(st.last_error, "AUTH ERR")

    def test_twitch_active_scene_and_viewers_tile_and_config_persistence(self):
        import os
        import stat
        import tempfile
        from unittest.mock import patch
        from linuxdeck.config import KeyConfig, load_profile, save_profile
        from linuxdeck.controller import StreamControllerEngine
        import linuxdeck.controller as ctrl_mod

        with patch.dict("os.environ", {}, clear=True):
            profile = create_default_profile()
            profile.pages[0].keys[0] = KeyConfig("Main", "scene", "#00FF66", "obs_scene", "Scene")
            profile.pages[0].keys[1] = KeyConfig("Alt", "scene", "#00E5FF", "obs_scene", "Alt Scene")
            profile.pages[0].keys[7] = KeyConfig("Viewers", "viewers", "#9146FF", "stream_viewers", "")

            engine = StreamControllerEngine(profile=profile)
            engine.obs.connected = True
            engine.obs.current_scene = "Scene"
            engine.obs.streaming = True

            # 1. Unconfigured: active scene shows ACTIVE / ON; viewers tile shows SET API / CFG
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                tile_active = engine._build_key_tile_image(0, profile.pages[0].keys[0])
                self.assertEqual(tile_active.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "ACTIVE")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "ON")

                tile_vw_unconf = engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(tile_vw_unconf.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "SET API")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "CFG")

            # 2. StarStream auto-discovers twitch_channel without overriding explicit config
            engine._process_sc_state_payload({"twitch_channel": "StreamSG"})
            self.assertEqual(engine.twitch.effective_channel, "streamsg")

            engine.twitch.configure("ExplicitChan", "cid", "sec")
            engine._process_sc_state_payload({"twitch_channel": "StreamSG"})
            self.assertEqual(engine.twitch.effective_channel, "explicitchan")
            engine.twitch.configure("", "cid", "sec")
            self.assertEqual(engine.twitch.effective_channel, "streamsg")

            # 3. Live with 42 viewers -> active scene tile shows "42 VIEWERS" + "LIVE"; inactive keeps READY
            with engine.twitch._lock:
                engine.twitch._state.configured = True
                engine.twitch._state.live = True
                engine.twitch._state.viewer_count = 42
                engine.twitch._state.peak_viewers = 42
                engine.twitch._state.viewer_history = [42.0]
                engine.twitch._state.last_updated_mono = 100.0
                engine.twitch._state.last_error = ""

            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                engine._build_key_tile_image(0, profile.pages[0].keys[0])
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "42 VIEWERS")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "LIVE")

                engine._build_key_tile_image(1, profile.pages[0].keys[1])
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "READY")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "")

                # Viewers tile with single sample shows LIVE badge and no sparkline
                engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "42 VIEWERS")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "LIVE")
                self.assertIsNone(spy_render.call_args.kwargs["sparkline"])

            # 4. Disabling show_viewers_on_active_scene reverts active scene to ACTIVE / ON
            engine.profile.show_viewers_on_active_scene = False
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                engine._build_key_tile_image(0, profile.pages[0].keys[0])
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "ACTIVE")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "ON")
            engine.profile.show_viewers_on_active_scene = True

            # 5. Viewers tile across sparkline, 0-viewer, offline, and error states
            with engine.twitch._lock:
                engine.twitch._state.viewer_history = [30.0, 42.0]
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                t_spark = engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(t_spark.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["badge"], "")
                self.assertIsNotNone(spy_render.call_args.kwargs["sparkline"])

            with engine.twitch._lock:
                engine.twitch._state.viewer_count = 0
                engine.twitch._state.viewer_history = [0.0, 0.0]
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                t_zero = engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(t_zero.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "0 VIEWERS")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "LIVE")
                self.assertIsNone(spy_render.call_args.kwargs["sparkline"])

            with engine.twitch._lock:
                engine.twitch._state.live = False
                engine.twitch._state.viewer_history = []
                engine.twitch._state.last_updated_mono = 101.0
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                t_off = engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(t_off.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "OFFLINE")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "TW")

            with engine.twitch._lock:
                engine.twitch._state.last_error = "AUTH ERR"
            with patch("linuxdeck.controller.render_key_tile", wraps=render_key_tile) as spy_render:
                t_err = engine._build_key_tile_image(7, profile.pages[0].keys[7])
                self.assertEqual(t_err.size, (90, 90))
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "AUTH ERR")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "ERR")

                engine._build_key_tile_image(0, profile.pages[0].keys[0])
                self.assertEqual(spy_render.call_args.kwargs["subtitle"], "TW AUTH")
                self.assertEqual(spy_render.call_args.kwargs["badge"], "ON")

            # 6. Icon renders cleanly
            for act_flag in (False, True):
                eye_tile = render_key_tile(
                    title="Viewers",
                    subtitle="42 VIEWERS",
                    icon="viewers",
                    accent_color="#9146FF",
                    active=act_flag,
                )
                self.assertEqual(eye_tile.size, (90, 90))

            # 7. save_profile / load_profile round-trip & 0o600 permissions + auto_configure preservation
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg_path = os.path.join(tmpdir, "config.json")
                profile.twitch_channel = "StreamSG"
                profile.twitch_client_id = "my_client_id"
                profile.twitch_client_secret = "my_super_secret"
                profile.show_viewers_on_active_scene = False
                save_profile(profile, cfg_path)

                mode_bits = stat.S_IMODE(os.stat(cfg_path).st_mode)
                self.assertEqual(mode_bits, 0o600)

                loaded = load_profile(cfg_path)
                self.assertEqual(loaded.twitch_channel, "StreamSG")
                self.assertEqual(loaded.twitch_client_id, "my_client_id")
                self.assertEqual(loaded.twitch_client_secret, "my_super_secret")
                self.assertFalse(loaded.show_viewers_on_active_scene)

                engine2 = StreamControllerEngine(profile=loaded)
                with patch.object(ctrl_mod, "save_profile", lambda p: save_profile(p, cfg_path)):
                    new_prof = engine2.auto_configure_for_system()
                self.assertEqual(new_prof.twitch_channel, "StreamSG")
                self.assertEqual(new_prof.twitch_client_id, "my_client_id")
                self.assertEqual(new_prof.twitch_client_secret, "my_super_secret")
                self.assertFalse(new_prof.show_viewers_on_active_scene)

    def test_sc5_passphrase_discovery_and_formatters(self):
        import os
        import tempfile
        from linuxdeck.integrations.sc_telemetry import (
            discover_sc_passphrase,
            format_sc_altitude,
            format_sc_distance,
            format_sc_duration,
            format_sc_speed,
            format_sc_uec,
            validate_passphrase,
        )

        # Validation rules
        self.assertEqual(validate_passphrase("  pilot-vanguard-missile \n"), ("pilot-vanguard-missile", None))
        self.assertEqual(validate_passphrase("   "), (None, None))
        self.assertIsNotNone(validate_passphrase("pilot-vänguard")[1])
        self.assertIsNotNone(validate_passphrase("a" * 129)[1])

        # Formatting rules
        self.assertEqual(format_sc_speed(216.0), "216")
        self.assertEqual(format_sc_speed(1_250_000.0), "1.25M")
        self.assertEqual(format_sc_altitude(None), "—")
        self.assertEqual(format_sc_altitude(1_500_000.0), "—")
        self.assertEqual(format_sc_altitude(25_400.0), "25k")
        self.assertEqual(format_sc_altitude(842.0), "842m")
        self.assertEqual(format_sc_distance(500.0), "500m")
        self.assertEqual(format_sc_distance(12_340_000_000.0), "12.34Gm")
        self.assertEqual(format_sc_duration(125.0), "2:05")
        self.assertEqual(format_sc_uec(1_250_000), "1.25M")

        # Case-insensitive Linux Wine prefix discovery (attributes.xml & user.cfg fallback)
        with tempfile.TemporaryDirectory() as tmpdir:
            live_dir = os.path.join(tmpdir, "LIVE")
            prof_dir = os.path.join(live_dir, "user", "client", "0", "Profiles", "default")
            os.makedirs(prof_dir, exist_ok=True)
            attr_path = os.path.join(prof_dir, "attributes.xml")
            with open(attr_path, "w", encoding="utf-8") as f:
                f.write('<Attributes><Attr name="GameTelemetryPassphrase" value="nebula-falcon-42"/></Attributes>')

            pw, src = discover_sc_passphrase(roots=[live_dir])
            self.assertEqual(pw, "nebula-falcon-42")
            self.assertIn("attributes.xml", src)

            os.remove(attr_path)
            with open(os.path.join(live_dir, "USER.cfg"), "w", encoding="utf-8") as f:
                f.write("server.game.telemetry.enabled = 1\nserver.game.telemetry.passphrase = cfg-secret-99\n")

            pw2, src2 = discover_sc_passphrase(roots=[live_dir])
            self.assertEqual(pw2, "cfg-secret-99")
            self.assertIn("user.cfg", src2)

    def test_sc5_grpc_live_stream_actions_and_engine_integration(self):
        import concurrent.futures
        import os
        import stat
        import tempfile
        from unittest.mock import patch
        import grpc
        import linuxdeck.controller as ctrl_mod
        from linuxdeck.controller import StreamControllerEngine
        from linuxdeck.config import DialConfig, load_profile, save_profile
        from linuxdeck.integrations.sc_proto.sc.game.telemetry.v1 import api_pb2, api_pb2_grpc, types_pb2
        from linuxdeck.integrations.sc_telemetry import (
            SCTelemetryClient,
            eval_sc_annunciator,
            eval_sc_gauge,
            eval_sc_toggle,
        )

        triggered_calls: list[tuple[str, int]] = []

        class _MockSC5Servicer(api_pb2_grpc.GameTelemetryServiceServicer):
            def _check_auth(self, context):
                md = dict(context.invocation_metadata())
                if md.get("authorization") != "Bearer test-pass-50":
                    context.abort(grpc.StatusCode.UNAUTHENTICATED, "bad passphrase")

            def ListTriggerableActions(self, request, context):
                self._check_auth(context)
                return api_pb2.ListTriggerableActionsResponse(
                    actions=[
                        api_pb2.TriggerableAction(action_name="v_toggle_landing_system", category="spaceship_movement", holdable=False),
                        api_pb2.TriggerableAction(action_name="v_invoke_ping", category="spaceship_radar", holdable=True),
                    ]
                )

            def TriggerGameAction(self, request, context):
                self._check_auth(context)
                triggered_calls.append((request.action_name, int(request.hold_ms) if request.HasField("hold_ms") else 0))
                return api_pb2.TriggerGameActionResponse(
                    status=api_pb2.TRIGGER_GAME_ACTION_STATUS_OK,
                    message="triggered",
                )

            def TelemetryStream(self, request, context):
                self._check_auth(context)
                frame = api_pb2.TelemetryStreamResponse(
                    header=types_pb2.FrameHeader(sequence=42, game_time_unix_ms=1700000000000),
                    game=types_pb2.GameFrame(
                        state=types_pb2.GAME_STATE_IN_GAME,
                        game_mode="SC_Default",
                        debug=types_pb2.GameDebugInfo(
                            fps=72.5,
                            frame_time_ms=13.8,
                            shard_name="us-east-01",
                            server=types_pb2.ServerPerformance(fps=24.2),
                            network=types_pb2.NetworkStats(ping_ms=28.0),
                        ),
                    ),
                    actor=types_pb2.ActorFrame(
                        vitals=types_pb2.ActorVitals(
                            health=types_pb2.Gauge(current=88.0, max=100.0),
                            oxygen=types_pb2.Gauge(current=95.0, max=100.0),
                        ),
                        state=types_pb2.ActorState(
                            locomotion=types_pb2.ACTOR_LOCOMOTION_STATE_SEATED,
                            crew_role=types_pb2.ACTOR_CREW_ROLE_PILOT,
                            operator_mode=types_pb2.ACTOR_OPERATOR_MODE_FLIGHT,
                            uec_balance=1_450_000,
                            crime_stat=2,
                            player_name="StreamSG",
                            location=types_pb2.ActorLocation(
                                hierarchy=[
                                    types_pb2.LocationName(id="stanton", display_name="Stanton"),
                                    types_pb2.LocationName(id="area18", display_name="Area18"),
                                ],
                                jurisdiction=types_pb2.LocationName(id="arccorp", display_name="ArcCorp"),
                                armistice_zone=True,
                            ),
                            tracked_contract=types_pb2.ActorContract(
                                revision=3,
                                details=types_pb2.ContractDetails(
                                    title="Bounty Hunter",
                                    objectives_completed=1,
                                    objectives_total=3,
                                ),
                            ),
                        ),
                    ),
                    vehicle=types_pb2.VehicleFrame(
                        state=types_pb2.VehicleState(
                            name="F8C Lightning",
                            lights_enabled=True,
                            health=0.92,
                            shields=types_pb2.VehicleShields(level=0.76, faces=[0.8, 0.7, 0.75, 0.8]),
                            master_mode=types_pb2.VehicleMasterModeState(
                                mode=types_pb2.VEHICLE_MASTER_MODE_SCM, spooled=True
                            ),
                            quantum_travel=types_pb2.VehicleQuantumTravel(
                                state=types_pb2.QUANTUM_TRAVEL_STATE_IDLE
                            ),
                            annunciators=types_pb2.VehicleAnnunciator(
                                pwr=types_pb2.VehicleAnnunciator.ANNUNCIATOR_STATE_NOMINAL,
                                misl=types_pb2.VehicleAnnunciator.ANNUNCIATOR_STATE_MAJOR_FLASHING,
                            ),
                            flight=types_pb2.VehicleFlight(
                                state=types_pb2.VehicleFlightState(
                                    is_landed=False,
                                    gear=types_pb2.VEHICLE_COMPONENT_DEPLOYMENT_STATE_DEPLOYED,
                                ),
                                settings=types_pb2.VehicleFlightSettings(
                                    ifcs_coupled=types_pb2.Availability(enabled=True, active=True),
                                    ifcs_speed_limiter=types_pb2.Availability(enabled=True, active=False),
                                ),
                                instruments=types_pb2.VehicleFlightInstruments(
                                    speed=100.0,
                                    hydrogen_fuel=0.64,
                                    quantum_fuel=0.45,
                                    altitude=12500.0,
                                    heading=185.0,
                                ),
                            ),
                        )
                    ),
                )
                yield frame
                time.sleep(0.4)

        server = grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=4))
        api_pb2_grpc.add_GameTelemetryServiceServicer_to_server(_MockSC5Servicer(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()

        client = SCTelemetryClient(enabled=True, host="127.0.0.1", port=port, passphrase="test-pass-50")
        try:
            client.start()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not client.snapshot.has_vehicle:
                time.sleep(0.03)

            snap = client.snapshot
            self.assertEqual(snap.connection_state, "CONNECTED")
            self.assertEqual(len(snap.triggerable_actions), 2)
            self.assertEqual(snap.vehicle_name, "F8C Lightning")
            self.assertAlmostEqual(snap.speed_kmh, 360.0, places=1)
            self.assertEqual(snap.context_role, "pilot")
            self.assertEqual(snap.contract_title, "Bounty Hunter")

            # Verify TriggerGameAction (tap & holdable)
            ok1, _ = client.trigger_action("v_toggle_landing_system")
            ok2, _ = client.trigger_action("v_invoke_ping", hold_ms=1200)
            self.assertTrue(ok1)
            self.assertTrue(ok2)
            self.assertEqual(triggered_calls, [("v_toggle_landing_system", 0), ("v_invoke_ping", 1200)])

            # Verify gauge / toggle / annunciator evaluators
            self.assertEqual(eval_sc_gauge(snap, "speed")["value"], "360")
            self.assertEqual(eval_sc_gauge(snap, "shields")["value"], "76%")
            self.assertEqual(eval_sc_gauge(snap, "crimestat")["value"], "CS 2")
            self.assertEqual(eval_sc_gauge(snap, "mission")["value"], "1/3")
            self.assertEqual(eval_sc_toggle(snap, "gear")["state_text"], "DOWN")
            self.assertEqual(eval_sc_toggle(snap, "master_mode")["state_text"], "SCM")
            self.assertEqual(eval_sc_annunciator(snap, "summary")["title"], "MISL")
            self.assertEqual(eval_sc_annunciator(snap, "summary")["severity"], "major")

            # Verify stale detection after >5s
            self.assertTrue(client.check_stale(now_mono=snap.last_frame_mono + 6.0))
            self.assertEqual(client.snapshot.connection_state, "STALE")
        finally:
            client.stop()
            server.stop(grace=0.2)

        # Verify StreamControllerEngine SC 5.0 pages, dial strip, auto page switching, & config persistence
        profile = create_default_profile()
        profile.sc_auto_page_switch = True
        profile.dials[5] = DialConfig("FLIGHT", "#00E5FF", "sc_dial", "flight", 1)
        engine = StreamControllerEngine(profile=profile)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            with patch.object(ctrl_mod, "save_profile", lambda p: save_profile(p, cfg_path)):
                added = engine.add_sc5_cockpit_pages()
                self.assertEqual(added, 2)
                self.assertEqual(engine.add_sc5_cockpit_pages(), 0)

                # Switch to SC: Pilot page and render all 12 tiles + sc_dial strip
                pilot_idx = next(i for i, p in enumerate(engine.profile.pages) if p.name == "SC: Pilot")
                engine.current_page_index = 0
                engine._on_sc5_context_changed("pilot", engine.sc_telemetry.snapshot)
                self.assertEqual(engine.current_page_index, pilot_idx)

                engine.render_all(push_to_hardware=False, force_full=True)
                self.assertEqual(engine.last_screen_image.size, (480, 270))

                # Rotate SC flight dial to cycle tabs
                engine._on_hw_dial_rotate(5, 1)
                self.assertEqual(engine._sc_dial_tabs.get(5), 1)

                # Persist passphrase with 0o600 permissions
                engine.configure_sc_telemetry(
                    enabled=True,
                    host="127.0.0.1",
                    port=2942,
                    passphrase="my-sc5-passphrase",
                    auto_page_switch=True,
                )
                mode_bits = stat.S_IMODE(os.stat(cfg_path).st_mode)
                self.assertEqual(mode_bits, 0o600)
                loaded = load_profile(cfg_path)
                self.assertEqual(loaded.sc_telemetry_passphrase, "my-sc5-passphrase")
                self.assertTrue(loaded.sc_auto_page_switch)


if __name__ == "__main__":
    unittest.main()

