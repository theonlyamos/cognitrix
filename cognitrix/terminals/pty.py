"""A shell in a pseudo-terminal on this machine.

POSIX uses the standard ``pty`` module; Windows uses ConPTY through
pywinpty. Output is read on a thread and handed to ``on_data`` as text;
``on_exit`` gets the exit code once the shell is gone.

The same class serves the desktop app's own terminals, the sandbox (it runs
``docker exec -it`` inside one) and a paired PC's connector.
"""
from __future__ import annotations

import codecs
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

logger = logging.getLogger('cognitrix.terminals')

IS_WINDOWS = sys.platform == 'win32'
READ_CHUNK = 65536


class PtyError(RuntimeError):
    """The shell could not start (message is shown to the person)."""


def default_shell() -> tuple[list[str], str]:
    """The person's own interactive shell: (argv, label).

    ``COGNITRIX_SHELL`` (Settings) wins, like for the Bash tool.
    """
    from cognitrix.common.shell import detect_shell

    path, flavor = detect_shell()
    name = Path(path).name
    if flavor == 'powershell':
        return [path, '-NoLogo'], 'PowerShell'
    if flavor == 'cmd':
        return [path], 'cmd'
    if IS_WINDOWS:
        return [path, '--login', '-i'], name.removesuffix('.exe')
    return [path, '-l'] if name in ('bash', 'zsh', 'fish') else [path], name


def shell_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a person's shell: this process's own, minus the
    engine's private settings, with a colour terminal."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('COGNITRIX_')}
    if getattr(sys, 'frozen', False):
        # The packaged engine points library paths at its own bundle; the
        # person's programs need the paths they started with.
        for key in ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH'):
            original = env.pop(f'{key}_ORIG', None)
            if original is not None:
                env[key] = original
            else:
                env.pop(key, None)
        for key in ('_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_ARCHIVE_FILE', '_PYI_PARENT_PROCESS_LEVEL',
                    'TCL_LIBRARY', 'TK_LIBRARY'):
            env.pop(key, None)
    env['TERM'] = 'xterm-256color'
    env['COLORTERM'] = 'truecolor'
    env['TERM_PROGRAM'] = 'Cognitrix'
    if not IS_WINDOWS:
        env.setdefault('LANG', 'C.UTF-8')
    env.update(extra or {})
    return env


def _clamp(cols: int, rows: int) -> tuple[int, int]:
    return max(10, min(int(cols or 80), 500)), max(4, min(int(rows or 24), 300))


def session_pids(sid: int) -> set[int]:
    """Processes in session ``sid`` (POSIX): /proc on Linux, else pgrep."""
    if IS_WINDOWS or sid <= 0:
        return set()
    out: set[int] = set()
    proc = Path('/proc')
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / 'stat').read_text()
            except OSError:
                continue
            # pid (comm) state ppid pgrp session ...; comm may hold spaces.
            fields = stat[stat.rfind(')') + 2:].split()
            if len(fields) > 3 and fields[3] == str(sid):
                out.add(int(entry.name))
        return out
    try:
        found = subprocess.run(['pgrep', '-s', str(sid)], capture_output=True, text=True, timeout=5)  # noqa: S603,S607
    except (OSError, subprocess.SubprocessError):
        return out
    for line in found.stdout.split():
        if line.isdigit():
            out.add(int(line))
    return out


class LocalPty:
    """One process in a pseudo-terminal."""

    def __init__(self, argv: Sequence[str], *, cwd: str | os.PathLike[str] | None,
                 env: Mapping[str, str] | None = None, cols: int = 80, rows: int = 24,
                 on_data: Callable[[str], None], on_exit: Callable[[int | None], None]):
        if not argv:
            raise PtyError('No program to run.')
        self.argv = list(argv)
        self.cwd = str(cwd) if cwd else None
        self.on_data = on_data
        self.on_exit = on_exit
        self.exit_code: int | None = None
        self.closed = False
        self._lock = threading.Lock()
        self._exited = threading.Event()
        # The shell itself ended (its terminal may stay open while something it
        # started in the background still holds it).
        self._shell_done = threading.Event()
        self._shell_code: int | None = None
        cols, rows = _clamp(cols, rows)
        program = shutil.which(self.argv[0]) or self.argv[0]
        self.argv[0] = program
        if self.cwd and not os.path.isdir(self.cwd):
            raise PtyError(f'The folder {self.cwd} does not exist.')
        if IS_WINDOWS:
            self._start_windows(dict(env or os.environ), cols, rows)
        else:
            self._start_posix(dict(env or os.environ), cols, rows)
        self._reader = threading.Thread(target=self._read_loop, name='terminal-reader', daemon=True)
        self._reader.start()
        if self._proc is not None:
            threading.Thread(target=self._wait_shell, name='terminal-waiter', daemon=True).start()

    # -- POSIX -----------------------------------------------------------------
    def _start_posix(self, env: dict[str, str], cols: int, rows: int) -> None:
        import fcntl
        import pty
        import termios

        master, slave = pty.openpty()
        self._set_size(slave, cols, rows)

        def child_setup() -> None:  # runs in the child, after its new session started
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self._proc = subprocess.Popen(  # noqa: S603 - the person's own shell
                self.argv, stdin=slave, stdout=slave, stderr=slave, cwd=self.cwd, env=env,
                start_new_session=True, preexec_fn=child_setup, close_fds=True)
        except (OSError, subprocess.SubprocessError) as exc:
            os.close(master)
            os.close(slave)
            raise PtyError(f"Couldn't start {Path(self.argv[0]).name}: {exc}") from None
        os.close(slave)
        self._fd = master
        self._win = None

    @staticmethod
    def _set_size(fd: int, cols: int, rows: int) -> None:
        import fcntl
        import struct
        import termios

        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))

    # -- Windows -------------------------------------------------------------------
    def _start_windows(self, env: dict[str, str], cols: int, rows: int) -> None:  # pragma: no cover - Windows
        try:
            from winpty import PtyProcess
        except ImportError:
            raise PtyError('Terminals need pywinpty on Windows. Reinstall Cognitrix.') from None
        try:
            self._win = PtyProcess.spawn(self.argv, cwd=self.cwd, env=env, dimensions=(rows, cols))
        except Exception as exc:
            raise PtyError(f"Couldn't start {Path(self.argv[0]).name}: {exc}") from None
        self._proc = None
        self._fd = -1

    # -- running -----------------------------------------------------------------
    @property
    def pid(self) -> int | None:
        if self._win is not None:  # pragma: no cover - Windows
            return getattr(self._win, 'pid', None)
        return self._proc.pid if self._proc is not None else None

    def _read_loop(self) -> None:
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            while True:
                if self._win is not None:  # pragma: no cover - Windows
                    try:
                        text = self._win.read(READ_CHUNK)
                    except EOFError:
                        break
                    if not text:
                        if not self._win.isalive():
                            break
                        time.sleep(0.01)
                        continue
                else:
                    try:
                        chunk = os.read(self._fd, READ_CHUNK)
                    except OSError:  # EIO once the shell and its children closed the terminal
                        break
                    if not chunk:
                        break
                    text = decoder.decode(chunk)
                if text:
                    try:
                        self.on_data(text)
                    except Exception:
                        logger.debug('A terminal reader callback failed', exc_info=True)
            tail = decoder.decode(b'', final=True) if self._win is None else ''
            if tail:
                self.on_data(tail)
        finally:
            self._finish()

    def _finish(self) -> None:
        code: int | None = None
        try:
            if self._win is not None:  # pragma: no cover - Windows
                for _ in range(50):
                    if not self._win.isalive():
                        break
                    time.sleep(0.02)
                code = self._win.exitstatus
            elif self._proc is not None:
                if not self._shell_done.wait(5):
                    self._kill_session(signal.SIGKILL)
                    self._shell_done.wait(5)
                code = self._shell_code
        except Exception:
            logger.debug('Could not read a terminal exit code', exc_info=True)
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
        self.exit_code = code
        self.closed = True
        self._exited.set()
        try:
            self.on_exit(code)
        except Exception:
            logger.debug('A terminal exit callback failed', exc_info=True)

    def write(self, data: str) -> None:
        if self.closed or not data:
            return
        with self._lock:
            if self._win is not None:  # pragma: no cover - Windows
                self._win.write(data)
                return
            raw = data.encode('utf-8', errors='replace')
            while raw and self._fd >= 0:
                try:
                    sent = os.write(self._fd, raw)
                except BlockingIOError:
                    time.sleep(0.005)
                    continue
                except OSError:
                    return
                raw = raw[sent:]

    def resize(self, cols: int, rows: int) -> None:
        if self.closed:
            return
        cols, rows = _clamp(cols, rows)
        try:
            if self._win is not None:  # pragma: no cover - Windows
                self._win.setwinsize(rows, cols)
            elif self._fd >= 0:
                self._set_size(self._fd, cols, rows)
        except Exception:
            logger.debug('Could not resize a terminal', exc_info=True)

    def _wait_shell(self) -> None:
        """POSIX: notice the shell ending even while a job it left behind keeps
        the terminal open, and end that job too, so the terminal closes."""
        try:
            self._shell_code = self._proc.wait()
        except Exception:
            self._shell_code = None
        self._shell_done.set()
        if self._exited.wait(0.5):
            return
        self._kill_session(signal.SIGHUP)
        if not self._exited.wait(1.5):
            self._kill_session(signal.SIGKILL)

    def _kill_session(self, sig: int) -> None:
        """Signal every process still in the shell's session: its own process
        group, the jobs it started (each in a group of its own) and whatever
        those left behind, which would otherwise outlive the terminal."""
        if self._proc is None:
            return
        sid = self._proc.pid
        for pid in session_pids(sid) | {sid}:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def close(self, wait: float = 2.0) -> None:
        """End the shell and everything it started in its terminal."""
        if self.closed:
            return
        if self._win is not None:  # pragma: no cover - Windows
            try:
                self._win.terminate(force=True)
            except Exception:
                pass
        else:
            self._kill_session(signal.SIGHUP)
            if not self._exited.wait(wait):
                self._kill_session(signal.SIGKILL)
        self._exited.wait(wait)

    def wait(self, timeout: float | None = None) -> bool:
        return self._exited.wait(timeout)
