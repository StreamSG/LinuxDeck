"""CLI and GUI entry point for LinuxDeck."""

from __future__ import annotations

import argparse
import fcntl
import glob
import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import Optional

from linuxdeck import __version__
from linuxdeck.controller import StreamControllerEngine


def _runtime_dir() -> str:
    rdir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if os.path.isdir(rdir) and os.access(rdir, os.W_OK):
        return rdir
    return "/tmp"


def _lock_and_socket_paths() -> tuple[str, str]:
    rdir = _runtime_dir()
    uid = os.getuid()
    suffix = "" if rdir.startswith("/run/user/") else f"-{uid}"
    return (
        os.path.join(rdir, f"linuxdeck{suffix}.lock"),
        os.path.join(rdir, f"linuxdeck{suffix}.sock"),
    )


def _can_connect_unix_socket(path: str) -> bool:
    if not os.path.exists(path):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _ensure_display_ready(timeout_sec: float = 15.0) -> bool:
    """Wait until a Wayland or X11 display socket is actually connectable before initializing QApplication.

    Prevents Qt6 from calling qFatal()/abort() (SIGABRT core dump) if started early during login.
    """
    rdir = _runtime_dir()
    deadline = time.monotonic() + timeout_sec

    while True:
        # 1. Check Wayland socket
        wl_disp = os.environ.get("WAYLAND_DISPLAY", "")
        if wl_disp:
            wl_path = wl_disp if os.path.isabs(wl_disp) else os.path.join(rdir, wl_disp)
            if _can_connect_unix_socket(wl_path):
                return True
        else:
            for candidate in sorted(glob.glob(os.path.join(rdir, "wayland-*"))):
                if not candidate.endswith(".lock") and _can_connect_unix_socket(candidate):
                    os.environ["WAYLAND_DISPLAY"] = os.path.basename(candidate)
                    os.environ.setdefault("XDG_RUNTIME_DIR", rdir)
                    return True

        # 2. Check X11 socket
        x_disp = os.environ.get("DISPLAY", "")
        if x_disp:
            disp_num = x_disp.split(":")[-1].split(".")[0]
            if disp_num.isdigit() and _can_connect_unix_socket(f"/tmp/.X11-unix/X{disp_num}"):
                return True
        else:
            for candidate in sorted(glob.glob("/tmp/.X11-unix/X*")):
                disp_num = os.path.basename(candidate)[1:]
                if disp_num.isdigit() and _can_connect_unix_socket(candidate):
                    os.environ["DISPLAY"] = f":{disp_num}"
                    return True

        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _signal_existing_instance(sock_path: str, cmd: bytes = b"SHOW\n") -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(sock_path)
        s.sendall(cmd)
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _start_ipc_server(sock_path: str, on_show: callable) -> Optional[socket.socket]:
    try:
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        os.chmod(sock_path, 0o600)
        srv.listen(4)
    except OSError as exc:
        logging.debug("Could not bind IPC socket %s: %s", sock_path, exc)
        return None

    def _accept_loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            try:
                data = conn.recv(64)
                if b"SHOW" in data:
                    on_show()
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    t = threading.Thread(target=_accept_loop, name="linuxdeck-ipc", daemon=True)
    t.start()
    return srv


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="linuxdeck",
        description="LinuxDeck — Open-Source Linux Daemon & Control Center for Loupedeck & Razer Stream Controller",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run the background hardware daemon without launching the PyQt6 GUI",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Start the PyQt6 Control Center minimized to the system tray",
    )
    parser.add_argument(
        "--autoconfig",
        action="store_true",
        help="Re-scan this PC's audio devices, GPU/CPU sensors, OBS scenes, and apps to regenerate the profile",
    )
    parser.add_argument(
        "--autoconfig-only",
        action="store_true",
        help="Generate and save the auto-discovered profile for this PC, then exit immediately",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"LinuxDeck {__version__}",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.autoconfig_only:
        from linuxdeck.config import load_profile, CONFIG_PATH
        from linuxdeck.autodiscover import discover_system_environment
        env = discover_system_environment()
        load_profile(force_autoconfig=True)
        print(f"Auto-configured LinuxDeck profile saved to {CONFIG_PATH}")
        print(
            f"  • CPU:   {env.cpu_title}\n"
            f"  • GPU:   {env.gpu_title}\n"
            f"  • Audio: {env.primary_sink_title} / {env.primary_mic_title}"
        )
        return 0

    # Single-instance guard so multiple processes never fight over /dev/ttyACM*
    lock_path, sock_path = _lock_and_socket_paths()
    lock_file = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_file.write(f"{os.getpid()}\n")
        lock_file.flush()
    except BlockingIOError:
        if not args.headless and not args.tray:
            if _signal_existing_instance(sock_path, b"SHOW\n"):
                logging.info("LinuxDeck is already running; opened Control Center window.")
                return 0
        logging.info("LinuxDeck instance is already running; exiting duplicate invocation.")
        return 0

    if not args.headless:
        if not _ensure_display_ready(timeout_sec=15.0):
            logging.error("No Wayland or X11 display socket available after waiting 15s; exiting cleanly.")
            return 1

    engine = StreamControllerEngine(force_autoconfig=args.autoconfig)

    if args.headless:
        engine.start()

        def _sig_handler(_signum, _frame):
            engine.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
        logging.info("LinuxDeck running in headless daemon mode. Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            engine.stop()
        return 0

    from PyQt6.QtGui import QSessionManager
    from PyQt6.QtWidgets import QApplication
    from linuxdeck.gui import StreamControllerMainWindow, get_app_icon

    app = QApplication(sys.argv)
    app.setApplicationName("LinuxDeck")
    app.setDesktopFileName("linuxdeck")
    app.setWindowIcon(get_app_icon())
    if hasattr(app, "saveStateRequest") and hasattr(QSessionManager, "RestartHint"):
        app.saveStateRequest.connect(
            lambda mgr: mgr.setRestartHint(QSessionManager.RestartHint.RestartNever)
        )

    engine.start()
    window = StreamControllerMainWindow(engine, start_minimized=args.tray)
    ipc_srv = _start_ipc_server(sock_path, lambda: window.signals.show_requested.emit())

    def _qt_sigint(*_args):
        engine.stop()
        app.quit()

    signal.signal(signal.SIGINT, _qt_sigint)
    signal.signal(signal.SIGTERM, _qt_sigint)

    ret = app.exec()
    engine.stop()
    if ipc_srv is not None:
        try:
            ipc_srv.close()
        except OSError:
            pass
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass
    return ret


if __name__ == "__main__":
    sys.exit(main())
