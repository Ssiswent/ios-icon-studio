"""Bounded workspace paths, subprocesses, hashing, and no-clobber publication."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import selectors
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath


MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_PROCESS_SECONDS = 180
MAX_PROCESS_OUTPUT = 1024 * 1024


class StudioError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def portable_relative(value: object, *, allow_manifest: bool = False) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise StudioError("unsafe-path", "Path must be a nonempty normalized relative POSIX path")
    if value != __import__("unicodedata").normalize("NFC", value):
        raise StudioError("unsafe-path", "Path is not Unicode NFC normalized")
    if value.startswith("/") or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise StudioError("unsafe-path", "Absolute, backslash, and control-character paths are rejected")
    if ":" in value or any(c in value for c in '<>"|?*'):
        raise StudioError("unsafe-path", "Non-portable path characters are rejected")
    parts = value.split("/")
    if any(p in {"", ".", ".."} or p.endswith((".", " ")) for p in parts):
        raise StudioError("unsafe-path", "Traversal and non-normalized path components are rejected")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if any(p.split(".", 1)[0].upper() in reserved for p in parts):
        raise StudioError("unsafe-path", "Windows-reserved path components are rejected")
    folded = value.casefold()
    if not allow_manifest and (folded == "manifest.json" or folded.startswith("manifest.json/")):
        raise StudioError("unsafe-path", "The manifest path is reserved")
    return value


def workspace_root(value: str | Path) -> Path:
    root = Path(value).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise StudioError("invalid-workspace", "Workspace root must be a directory")
    return root


def checked_path(root: Path, value: object, *, allow_manifest: bool = False, must_exist: bool = True) -> Path:
    root = root.resolve(strict=True)
    rel = portable_relative(value, allow_manifest=allow_manifest)
    current = root
    parts = PurePosixPath(rel).parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            if must_exist or index < len(parts) - 1:
                raise StudioError("missing-input", f"Workspace path does not exist: {rel}")
            continue
        if stat.S_ISLNK(mode):
            raise StudioError("symlink-rejected", f"Symbolic links are rejected: {rel}")
        if index < len(parts) - 1 and not stat.S_ISDIR(mode):
            raise StudioError("path-conflict", f"A path ancestor is not a directory: {rel}")
    try:
        current.resolve(strict=must_exist).relative_to(root)
    except (OSError, ValueError):
        raise StudioError("path-escape", f"Workspace path escapes its root: {rel}") from None
    if must_exist and not current.is_file() and not current.is_dir():
        raise StudioError("special-file-rejected", f"Only regular files and directories are supported: {rel}")
    return current


def read_bounded(path: Path, limit: int = MAX_INPUT_BYTES) -> bytes:
    try:
        st = path.stat()
    except OSError as exc:
        raise StudioError("input-read-failed", str(exc)) from None
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
        raise StudioError("limit-exceeded", f"Input exceeds the {limit}-byte file limit")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise StudioError("limit-exceeded", f"Input exceeds the {limit}-byte file limit")
    return data


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, limit: int = MAX_INPUT_BYTES) -> tuple[str, int]:
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            count += len(chunk)
            if count > limit:
                raise StudioError("limit-exceeded", f"File exceeds the {limit}-byte limit")
            digest.update(chunk)
    return digest.hexdigest(), count


def mkdirs_confined(root: Path, relative: str) -> Path:
    current = root
    for part in PurePosixPath(portable_relative(relative)).parts:
        current = current / part
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            st = current.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise StudioError("path-conflict", f"Unsafe output ancestor: {current.name}") from None
    return current


def atomic_write_new(path: Path, data: bytes) -> None:
    if path.exists() or path.is_symlink():
        raise StudioError("destination-exists", f"Refusing to overwrite existing destination: {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".ios-icon-studio-", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp, path, follow_symlinks=False)
        except FileExistsError:
            raise StudioError("destination-exists", f"Refusing to overwrite existing destination: {path.name}") from None
        os.unlink(temp)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def publish_directory_exclusive(staging: Path, destination: Path) -> None:
    """Atomically publish on macOS with renameatx_np(RENAME_EXCL)."""
    if os.uname().sysname != "Darwin":
        raise StudioError("atomic-directory-publish-unavailable", "No-clobber atomic directory publication is verified only on macOS")
    if destination.exists() or destination.is_symlink():
        raise StudioError("destination-exists", f"Refusing to overwrite existing destination: {destination.name}")
    libc = ctypes.CDLL(None, use_errno=True)
    renameatx = getattr(libc, "renameatx_np", None)
    if renameatx is None:
        raise StudioError("atomic-directory-publish-unavailable", "renameatx_np is unavailable on this macOS host")
    renameatx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameatx.restype = ctypes.c_int
    at_fdcwd = -2
    rename_excl = 0x00000004
    result = renameatx(at_fdcwd, os.fsencode(staging), at_fdcwd, os.fsencode(destination), rename_excl)
    if result != 0:
        err = ctypes.get_errno()
        if err in {errno.EEXIST, errno.ENOTEMPTY}:
            raise StudioError("destination-exists", f"A concurrent writer created {destination.name}")
        raise StudioError("atomic-directory-publish-failed", os.strerror(err))


def run_bounded(args: list[str], *, cwd: Path, timeout: int = MAX_PROCESS_SECONDS, env: dict | None = None) -> dict:
    if not args or any(not isinstance(arg, str) or "\x00" in arg for arg in args):
        raise StudioError("invalid-command", "Subprocess arguments must be nonempty strings without NUL bytes")
    started = time.monotonic()
    try:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, start_new_session=True)
    except OSError as exc:
        raise StudioError("tool-launch-failed", str(exc)) from None
    selector = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    output = {"stdout": bytearray(), "stderr": bytearray()}
    overflow = False
    deadline = started + timeout
    try:
        while selector.get_map() or proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StudioError("tool-timeout", f"Tool exceeded {timeout} seconds")
            for key, _ in selector.select(min(remaining, 0.25)):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = output[key.data]
                if sum(len(value) for value in output.values()) + len(chunk) > MAX_PROCESS_OUTPUT:
                    overflow = True
                    raise StudioError("tool-output-limit", "Combined tool output exceeded the 1 MiB capture limit")
                target.extend(chunk)
        code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait()
        raise
    finally:
        selector.close()
        proc.stdout.close()
        proc.stderr.close()
    return {
        "returncode": code,
        "stdout": bytes(output["stdout"]).decode("utf-8", "replace"),
        "stderr": bytes(output["stderr"]).decode("utf-8", "replace"),
        "elapsed_seconds": round(time.monotonic() - started, 4),
    }
