from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import pwd
import secrets
import select
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import IO, Literal

from ..site_config import HandheldPdaSiteConfig
from .power_center import PowerCenterAutomationError

HandheldDisplayMode = Literal["headless", "desktop"]


class ManagedWineHandheldSession:
    """Launch Jandy's PDA.exe handheld simulator in its own Wine prefix."""

    def __init__(
        self,
        config: HandheldPdaSiteConfig,
        *,
        display_mode: HandheldDisplayMode = "headless",
    ) -> None:
        self._config = config
        self._display_mode = display_mode
        self._environment = {**os.environ, "WINEPREFIX": str(config.wine_prefix)}
        self._lock_handle: IO[str] | None = None
        self._xvfb: subprocess.Popen[str] | None = None
        self._application: subprocess.Popen[str] | None = None
        self._xauthority: Path | None = None
        self._display_lock_handle: IO[str] | None = None
        self._started = False

    @property
    def metadata(self) -> dict[str, object]:
        return {
            "managed": True,
            "display_mode": self._display_mode,
            "wine_prefix": str(self._config.wine_prefix),
            "port": self._config.port,
            "pda_executable": str(self._pda_executable()),
            "display": self._environment.get("DISPLAY"),
        }

    def start(self) -> None:
        if self._started:
            return
        try:
            self._acquire_prefix_lock()
            executable = self._pda_executable()
            if self._display_mode == "headless":
                self._start_xvfb()
            elif not self._environment.get("DISPLAY"):
                raise PowerCenterAutomationError(
                    "desktop PDA.exe display requires DISPLAY to be set"
                )
            command = self._wine_command(self._config.wine, str(executable))
            try:
                self._application = subprocess.Popen(
                    command,
                    cwd=executable.parent,
                    env=self._environment,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    start_new_session=True,
                )
            except OSError as error:
                raise PowerCenterAutomationError(
                    f"could not launch PDA.exe: {error}"
                ) from error
            self._wait_until_started()
            self._started = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._application is not None:
            self._stop_wine_prefix()
            if self._application.poll() is None:
                self._application.terminate()
                try:
                    self._application.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._application.kill()
                    self._application.wait(timeout=5)
            self._application = None
        if self._xvfb is not None:
            self._stop_process(self._xvfb)
            self._xvfb = None
        if self._xauthority is not None:
            self._xauthority.unlink(missing_ok=True)
            self._xauthority = None
        if self._display_lock_handle is not None:
            fcntl.flock(self._display_lock_handle, fcntl.LOCK_UN)
            self._display_lock_handle.close()
            self._display_lock_handle = None
        if self._lock_handle is not None:
            fcntl.flock(self._lock_handle, fcntl.LOCK_UN)
            self._lock_handle.close()
            self._lock_handle = None
        self._started = False

    def power_on(self) -> bool:
        """Send Alt+S to the PDA.exe window to toggle power on.

        The Jandy handheld simulator uses Alt+S as the "Switch Power" shortcut.
        """
        if self._display_mode == "headless" and self._xvfb is None:
            return False
        xdotool = shutil.which("xdotool")
        if xdotool is None:
            return False
        try:
            # Run xdotool as the Wine prefix owner so it can interact with the window
            command = self._wine_command(
                xdotool,
                "search",
                "--onlyvisible",
                "--name",
                "PDA",
                "key",
                "alt+s",
            )
            result = subprocess.run(
                command,
                check=False,
                env=self._environment,
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def _pda_executable(self) -> Path:
        configured = self._config.pda_executable
        executable = configured or self._installation() / "PDA.exe"
        try:
            resolved = executable.resolve(strict=True)
        except OSError as error:
            raise PowerCenterAutomationError(
                f"PDA.exe does not exist: {executable}"
            ) from error
        if not resolved.is_file():
            raise PowerCenterAutomationError(f"PDA.exe is not a file: {resolved}")
        return resolved

    def _installation(self) -> Path:
        drive_c = self._config.wine_prefix / "drive_c"
        for directory in ("Program Files (x86)", "Program Files"):
            candidate = drive_c / directory / "Alwin32"
            if candidate.is_dir():
                return candidate
        return drive_c / "Program Files" / "Alwin32"

    def _wait_until_started(self) -> None:
        assert self._application is not None
        deadline = time.monotonic() + self._config.startup_timeout_seconds
        while time.monotonic() < deadline:
            returncode = self._application.poll()
            if returncode is not None:
                raise PowerCenterAutomationError(
                    f"PDA.exe exited during startup with status {returncode}"
                )
            if time.monotonic() + 1.0 >= deadline:
                return
            time.sleep(0.1)

    def _acquire_prefix_lock(self) -> None:
        digest = hashlib.sha256(
            str(self._config.wine_prefix).encode("utf-8")
        ).hexdigest()[:16]
        path = Path("/tmp") / f"aqualinkd-validator-wine-{digest}.lock"
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            try:
                descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                descriptor = os.open(path, flags)
        try:
            handle = os.fdopen(descriptor, "r+", encoding="utf-8")
        except Exception:
            os.close(descriptor)
            raise
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            handle.close()
            raise PowerCenterAutomationError(
                "PDA.exe Wine prefix is already in use by another validator run: "
                f"{self._config.wine_prefix}"
            ) from error
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            handle.close()
            raise PowerCenterAutomationError(
                f"PDA.exe lock path is not a regular file: {path}"
            )
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\n")
        handle.flush()
        self._lock_handle = handle

    def _start_xvfb(self) -> None:
        executable = shutil.which("Xvfb")
        if executable is None:
            raise PowerCenterAutomationError(
                "headless PDA.exe display requires Xvfb"
            )
        if self._x11_socket_directory_is_usable():
            self._start_unix_xvfb(executable)
        else:
            self._start_tcp_xvfb(executable)

    def _start_unix_xvfb(self, executable: str) -> None:
        arguments = [
            executable,
            "-displayfd",
            "1",
            "-screen",
            "0",
            "1280x800x24",
            "-nolisten",
            "tcp",
            "-ac",
        ]
        process = subprocess.Popen(
            arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._xvfb = process
        assert process.stdout is not None
        deadline = time.monotonic() + self._config.startup_timeout_seconds
        display_number = ""
        while time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], 0.1)
            if ready:
                display_number = process.stdout.readline().strip()
                break
            if process.poll() is not None:
                break
        if not display_number.isdecimal():
            detail = ""
            self._stop_process(process)
            if process.stderr is not None:
                detail = process.stderr.read().strip()[-2000:]
            raise PowerCenterAutomationError(
                f"Xvfb failed to allocate a display: {detail or display_number}"
            )
        self._environment["DISPLAY"] = f":{display_number}"

    @staticmethod
    def _x11_socket_directory_is_usable() -> bool:
        socket_directory = Path("/tmp/.X11-unix")
        if not socket_directory.exists():
            return True
        mode = stat.S_IMODE(socket_directory.stat().st_mode)
        return bool(mode & stat.S_ISVTX)

    def _start_tcp_xvfb(self, executable: str) -> None:
        display_number = self._allocate_tcp_display()
        descriptor, raw_path = tempfile.mkstemp(
            prefix="aqualinkd-validator-xauth-",
            dir="/tmp",
        )
        os.close(descriptor)
        xauthority = Path(raw_path)
        self._xauthority = xauthority
        os.chmod(xauthority, 0o600)
        cookie = secrets.token_hex(16)
        xauth = shutil.which("xauth")
        if xauth is None:
            raise PowerCenterAutomationError(
                "authenticated Xvfb TCP fallback requires xauth"
            )
        authorization = subprocess.run(
            [
                xauth,
                "-f",
                str(xauthority),
                "add",
                f"127.0.0.1:{display_number}",
                "MIT-MAGIC-COOKIE-1",
                cookie,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if authorization.returncode != 0:
            raise PowerCenterAutomationError(
                "could not create Xvfb authorization: "
                f"{authorization.stderr.strip()}"
            )
        prefix = self._config.wine_prefix.stat()
        if os.geteuid() == 0 and prefix.st_uid != 0:
            os.chown(xauthority, prefix.st_uid, prefix.st_gid)
        self._environment["DISPLAY"] = f"127.0.0.1:{display_number}"
        self._environment["XAUTHORITY"] = str(xauthority)
        process = subprocess.Popen(
            [
                executable,
                f":{display_number}",
                "-screen",
                "0",
                "1280x800x24",
                "-nolisten",
                "unix",
                "-listen",
                "tcp",
                "-auth",
                str(xauthority),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._xvfb = process
        deadline = time.monotonic() + self._config.startup_timeout_seconds
        port = 6000 + display_number
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.05)
        self._stop_process(process)
        detail = ""
        if process.stderr is not None:
            detail = process.stderr.read().strip()[-2000:]
        raise PowerCenterAutomationError(
            f"Xvfb TCP fallback failed to start: {detail or 'no diagnostic'}"
        )

    def _allocate_tcp_display(self) -> int:
        import socket
        for display_number in range(100, 1000):
            lock_path = Path("/tmp") / (
                f"aqualinkd-validator-xdisplay-{display_number}.lock"
            )
            handle = self._open_shared_lock(lock_path)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.bind(("127.0.0.1", 6000 + display_number))
            except OSError:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
                continue
            self._display_lock_handle = handle
            return display_number
        raise PowerCenterAutomationError(
            "could not allocate an isolated Xvfb TCP display"
        )

    def _stop_wine_prefix(self) -> None:
        wineserver = shutil.which("wineserver")
        if wineserver is None:
            return
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                self._wine_command(wineserver, "-k"),
                check=False,
                capture_output=True,
                text=True,
                env=self._environment,
                timeout=5,
            )

    @staticmethod
    def _stop_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def _wine_command(self, *arguments: str) -> list[str]:
        prefix = self._config.wine_prefix.stat()
        owner = prefix.st_uid
        if os.geteuid() != 0 or owner == 0:
            return list(arguments)
        try:
            user = pwd.getpwuid(owner).pw_name
        except KeyError as error:
            raise PowerCenterAutomationError(
                f"Wine prefix owner UID {owner} has no local account"
            ) from error
        environment = [f"WINEPREFIX={self._config.wine_prefix}"]
        if "DISPLAY" in self._environment:
            environment.append(f"DISPLAY={self._environment['DISPLAY']}")
        if "XAUTHORITY" in self._environment:
            environment.append(f"XAUTHORITY={self._environment['XAUTHORITY']}")
        return [
            "runuser",
            "--user",
            user,
            "--",
            "env",
            *environment,
            *arguments,
        ]

    def _open_shared_lock(self, path: Path) -> IO[str]:
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            try:
                descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                descriptor = os.open(path, flags)
        try:
            if os.geteuid() == 0:
                prefix = self._config.wine_prefix.stat()
                os.fchown(descriptor, prefix.st_uid, prefix.st_gid)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise PowerCenterAutomationError(
                    f"PDA.exe lock path is not a regular file: {path}"
                )
            return os.fdopen(descriptor, "r+", encoding="utf-8")
        except Exception:
            os.close(descriptor)
            raise
