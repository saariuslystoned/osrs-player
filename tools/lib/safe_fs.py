"""Descriptor-relative filesystem boundary for durable writes and private reads.

Guard class: ``filesystem-boundary-safety``. Review kept finding the same
family of bugs in tools that write proof, state, or spools and read private
files: writes that follow a planted symlink or hard link out of the intended
tree, roots or ancestors that are symlinks, ``..`` and glob characters in proof
references, permission checks that ignore ACLs, world-readable directories and
spools, and outputs that a crash leaves half-written. This module is the one
place those operations live; ``tools/ci/check_safe_fs_boundary.py`` keeps raw
``open(..., "w")``, ``Path.write_*``, ``shutil.move`` and glob calls from
growing anywhere else.

Every operation takes an approved ``root`` (an absolute, already-resolved
directory path) and a repo-style relative path, and:

- opens the root by walking from ``/`` one component at a time with
  ``O_NOFOLLOW | O_DIRECTORY``, so a symlinked root or ancestor is refused;
- splits the relative path exactly once, refusing absolute paths, ``..``,
  NUL bytes and (for proof references) glob characters, and walks it the same
  descriptor-relative way, so nothing resolves outside the root;
- creates missing directories ``0700`` and files ``0600`` (callers may ask for
  a narrower owner-only mode, never group or other bits);
- stages writes inside an owner-only ACL-stripped sibling directory via an
  ``O_CREAT | O_EXCL | O_NOFOLLOW`` temporary file (so inherited parent ACLs
  never touch the file inode at creation), fsyncs it, renames it over the
  target with ``renameat`` and fsyncs the directory;
- refuses to replace a symlink, a directory, or a hard-linked file;
- reads private files only when they are regular, singly linked, owned by the
  effective user, carry no group/other mode bits, and have no extended ACL.

Platforms where ACLs cannot be inspected fail closed for private reads.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import secrets
import stat
import sys
from pathlib import Path, PurePath

DIR_MODE = 0o700
FILE_MODE = 0o600
GLOB_CHARS = frozenset("*?[]")
_MAX_PROOF_READ_BYTES = 64 * 1024 * 1024

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_LINUX_ACL_XATTRS = frozenset({"system.posix_acl_access", "system.posix_acl_default"})
_DARWIN_ACL_TYPE_EXTENDED = 0x00000100
_DARWIN_ACL_FIRST_ENTRY = 0


class UnsafePathError(ValueError):
    """A path, link, mode, or ACL that the boundary refuses."""


def relative_parts(rel: str | PurePath, *, allow_glob: bool = True) -> tuple[str, ...]:
    """Split ``rel`` once into safe components; refuse anything that could escape."""
    text = os.fspath(rel)
    if not isinstance(text, str):
        raise UnsafePathError("path must be text")
    if not text or "\0" in text:
        raise UnsafePathError(f"empty or NUL-bearing path: {text!r}")
    if text.startswith("/"):
        raise UnsafePathError(f"absolute path where a root-relative one is required: {text!r}")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    if not parts:
        raise UnsafePathError(f"path names the root itself: {text!r}")
    if ".." in parts:
        raise UnsafePathError(f"parent traversal in path: {text!r}")
    if not allow_glob and any(GLOB_CHARS.intersection(part) for part in parts):
        raise UnsafePathError(f"glob characters in a proof reference: {text!r}")
    return parts


def _open_dir(name: str, dir_fd: int) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise UnsafePathError(f"symlink or non-directory component: {name!r}") from exc
        raise


def open_root(root: str | PurePath) -> int:
    """Return a directory descriptor for ``root`` with no symlink anywhere on its path."""
    text = os.fspath(root)
    if not isinstance(text, str) or not text.startswith("/") or "\0" in text:
        raise UnsafePathError(f"approved root must be an absolute path: {text!r}")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise UnsafePathError(f"parent traversal in approved root: {text!r}")
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in parts:
            child = _open_dir(part, fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _walk(root_fd: int, parts: tuple[str, ...], *, create: bool) -> int:
    fd = os.dup(root_fd)
    try:
        for part in parts:
            try:
                child = _open_dir(part, fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, DIR_MODE, dir_fd=fd)
                child = _open_dir(part, fd)
                try:
                    os.fchmod(child, DIR_MODE)
                    _strip_extended_acl(child)
                    os.fchmod(child, DIR_MODE)
                    os.fsync(child)
                    os.fsync(fd)
                except BaseException:
                    os.close(child)
                    raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_owner_mode(mode: int) -> int:
    if mode & ~0o700:
        raise UnsafePathError(f"mode {mode:#o} grants group/other or special bits")
    return mode


def has_acl(fd: int) -> bool:
    """True when the open file carries an extended ACL; fails closed when unknowable."""
    if sys.platform.startswith("linux"):
        try:
            names = os.listxattr(fd)
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                return False
            raise
        return bool(_LINUX_ACL_XATTRS.intersection(names))
    if sys.platform == "darwin":
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        libc.acl_free.argtypes = [ctypes.c_void_p]
        acl = libc.acl_get_fd_np(fd, _DARWIN_ACL_TYPE_EXTENDED)
        if not acl:
            err = ctypes.get_errno()
            if err in (errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP):
                return False
            raise OSError(err, os.strerror(err))
        try:
            entry = ctypes.c_void_p()
            return libc.acl_get_entry(acl, _DARWIN_ACL_FIRST_ENTRY, ctypes.byref(entry)) == 0
        finally:
            libc.acl_free(acl)
    raise UnsafePathError(f"cannot verify ACLs on platform {sys.platform!r}")


def _strip_extended_acl(fd: int) -> None:
    """Clear inherited extended ACL entries on ``fd`` when present."""
    if not has_acl(fd):
        return
    if sys.platform.startswith("linux"):
        for attr in _LINUX_ACL_XATTRS:
            try:
                os.removexattr(fd, attr)
            except OSError as exc:
                if exc.errno not in (errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP):
                    raise
    elif sys.platform == "darwin":
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.acl_init.restype = ctypes.c_void_p
        libc.acl_init.argtypes = [ctypes.c_int]
        libc.acl_set_fd_np.restype = ctypes.c_int
        libc.acl_set_fd_np.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libc.acl_free.argtypes = [ctypes.c_void_p]
        empty = libc.acl_init(0)
        if not empty:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        try:
            if libc.acl_set_fd_np(fd, empty, _DARWIN_ACL_TYPE_EXTENDED) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
        finally:
            libc.acl_free(empty)
    if has_acl(fd):
        raise UnsafePathError("failed to strip inherited ACL from private file")


def ensure_private_dir(root: str | PurePath, rel: str | PurePath) -> Path:
    """Create (``0700``) or verify ``root/rel`` as a private ACL-free directory inside the root."""
    parts = relative_parts(rel)
    root_fd = open_root(root)
    try:
        dir_fd = _walk(root_fd, parts, create=True)
    finally:
        os.close(root_fd)
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafePathError(f"private directory target is not a directory: {rel!s}")
        if info.st_uid != os.geteuid():
            raise UnsafePathError(f"private directory is not owned by this user: {rel!s}")
        if info.st_mode & 0o7077:
            raise UnsafePathError(f"private directory grants group/other or special bits ({info.st_mode & 0o7777:#o}): {rel!s}")
        if has_acl(dir_fd):
            raise UnsafePathError(f"private directory carries an ACL: {rel!s}")
    finally:
        os.close(dir_fd)
    return Path(os.fspath(root), *parts)


def atomic_write(
    root: str | PurePath,
    rel: str | PurePath,
    data: bytes | str,
    *,
    mode: int = FILE_MODE,
    encoding: str = "utf-8",
    exclusive: bool = False,
) -> Path:
    """Atomically publish ``data``; exclusive creation refuses any existing target.

    Exclusive publication links the completed staged inode without replacing a
    concurrent creator's file. Both modes avoid writes through a target link.
    """
    _check_owner_mode(mode)
    parts = relative_parts(rel)
    payload = data.encode(encoding) if isinstance(data, str) else bytes(data)
    root_fd = open_root(root)
    try:
        dir_fd = _walk(root_fd, parts[:-1], create=True)
    finally:
        os.close(root_fd)
    name = parts[-1]
    try:
        try:
            current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None:
            if exclusive:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name)
            if not stat.S_ISREG(current.st_mode):
                raise UnsafePathError(f"refusing to replace a non-regular file or symlink: {name!r}")
            if current.st_nlink > 1:
                raise UnsafePathError(f"refusing to replace a hard-linked file: {name!r}")
        stage = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.d"
        os.mkdir(stage, DIR_MODE, dir_fd=dir_fd)
        stage_fd: int | None = None
        staged_tmp = False
        try:
            stage_fd = _open_dir(stage, dir_fd)
            stage_info = os.fstat(stage_fd)
            if stage_info.st_uid != os.geteuid():
                raise UnsafePathError(f"staging directory is not owned by this user: {stage!r}")
            os.fchmod(stage_fd, DIR_MODE)
            _strip_extended_acl(stage_fd)
            os.fchmod(stage_fd, DIR_MODE)
            if os.fstat(stage_fd).st_mode & 0o7077 or has_acl(stage_fd):
                raise UnsafePathError(f"failed to secure staging directory: {stage!r}")
            fd = os.open(
                "tmp",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                mode,
                dir_fd=stage_fd,
            )
            staged_tmp = True
            try:
                os.fchmod(fd, mode)
                _strip_extended_acl(fd)
                os.fchmod(fd, mode)
                view = memoryview(payload)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            if exclusive:
                os.link("tmp", name, src_dir_fd=stage_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                os.unlink("tmp", dir_fd=stage_fd)
            else:
                os.replace("tmp", name, src_dir_fd=stage_fd, dst_dir_fd=dir_fd)
            staged_tmp = False
            os.fsync(dir_fd)
        finally:
            if stage_fd is not None:
                if staged_tmp:
                    try:
                        os.unlink("tmp", dir_fd=stage_fd)
                    except FileNotFoundError:
                        pass
                os.close(stage_fd)
            try:
                os.rmdir(stage, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(dir_fd)
    return Path(os.fspath(root), *parts)


def open_lock(path: str | PurePath) -> tuple[int, bool]:
    """Open an absolute lock path without truncating or following a symlink.

    The caller creates the parent directory first.  Existing lock files are
    opened read/write, falling back to read-only for a file whose permissions
    do not allow writing; neither path modifies the existing inode.
    """
    text = os.fspath(path)
    if not isinstance(text, str) or not text.startswith("/") or "\0" in text:
        raise UnsafePathError(f"lock path must be absolute and NUL-free: {text!r}")
    parent = os.path.dirname(text)
    name = os.path.basename(text)
    if not name or name in (".", ".."):
        raise UnsafePathError(f"invalid lock path: {text!r}")
    # Lock paths may live under platform-managed roots such as macOS's
    # /var/folders, whose ancestors can themselves be symlinks.  The caller
    # already rejects a symlinked immediate parent; pin that parent directory
    # without changing the established lock-path acceptance rules.
    parent_fd = os.open(parent, _DIR_FLAGS)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            return (
                os.open(
                    name,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow | os.O_CLOEXEC,
                    0o600,
                    dir_fd=parent_fd,
                ),
                True,
            )
        except FileExistsError:
            try:
                return os.open(name, os.O_RDWR | nofollow | os.O_CLOEXEC, dir_fd=parent_fd), False
            except OSError:
                return os.open(name, os.O_RDONLY | nofollow | os.O_CLOEXEC, dir_fd=parent_fd), False
    finally:
        os.close(parent_fd)


def read_private(root: str | PurePath, rel: str | PurePath) -> bytes:
    """Read ``root/rel`` only if it is a private, singly linked, ACL-free regular file."""
    parts = relative_parts(rel)
    root_fd = open_root(root)
    try:
        dir_fd = _walk(root_fd, parts[:-1], create=False)
    finally:
        os.close(root_fd)
    try:
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafePathError(f"refusing to read through a symlink: {parts[-1]!r}") from exc
            raise
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError(f"private read target is not a regular file: {rel!s}")
        if info.st_nlink != 1:
            raise UnsafePathError(f"private read target is hard-linked: {rel!s}")
        if info.st_uid != os.geteuid():
            raise UnsafePathError(f"private read target is not owned by this user: {rel!s}")
        if info.st_mode & 0o7077:
            raise UnsafePathError(f"private read target is group/other accessible or has special bits: {rel!s}")
        if has_acl(fd):
            raise UnsafePathError(f"private read target carries an ACL: {rel!s}")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _open_proof_entry(dir_fd: int, name: str, display_ref: str) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENXIO, errno.EOPNOTSUPP):
            raise UnsafePathError(f"proof reference is a symlink or special file: {display_ref!r}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise UnsafePathError(f"proof reference is a symlink or special file: {display_ref!r}")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


class ProofRef:
    """Descriptor-pinned handle to a verified regular file or directory inside ``root``.

    Holds an ``O_RDONLY | O_NOFOLLOW`` file descriptor rather than returning a
    filesystem ``Path``, keeping reads and child lookups bound to the verified inode.
    """

    def __init__(self, fd: int, rel: str, info: os.stat_result) -> None:
        self._fd: int | None = fd
        self.rel = rel
        self.stat_result = info

    def _require_fd(self) -> int:
        if self._fd is None:
            raise ValueError(f"closed ProofRef: {self.rel!r}")
        return self._fd

    @property
    def fd(self) -> int:
        return self._require_fd()

    @property
    def is_file(self) -> bool:
        return stat.S_ISREG(self.stat_result.st_mode)

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.stat_result.st_mode)

    def close(self) -> None:
        if getattr(self, "_fd", None) is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def __del__(self) -> None:
        try:
            self.close()
        except OSError:
            pass

    def __enter__(self) -> ProofRef:
        self._require_fd()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def read_bytes(self, *, max_bytes: int = _MAX_PROOF_READ_BYTES) -> bytes:
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative: {max_bytes}")
        fd = self._require_fd()
        if not self.is_file:
            raise UnsafePathError(f"proof reference is a directory, not a regular file: {self.rel!r}")
        chunks: list[bytes] = []
        offset = 0
        while True:
            chunk = os.pread(fd, 1 << 16, offset)
            if not chunk:
                break
            offset += len(chunk)
            if offset > max_bytes:
                raise UnsafePathError(f"proof reference exceeds max_bytes ({max_bytes}): {self.rel!r}")
            chunks.append(chunk)
        return b"".join(chunks)

    def read_text(self, encoding: str = "utf-8", *, max_bytes: int = _MAX_PROOF_READ_BYTES) -> str:
        return self.read_bytes(max_bytes=max_bytes).decode(encoding)

    def listdir(self) -> list[str]:
        fd = self._require_fd()
        if not self.is_dir:
            raise UnsafePathError(f"proof reference is a regular file, not a directory: {self.rel!r}")
        scan_fd = os.open(".", _DIR_FLAGS, dir_fd=fd)
        try:
            return sorted(os.listdir(scan_fd))
        finally:
            os.close(scan_fd)

    def open_child(self, rel: str | PurePath) -> ProofRef:
        fd = self._require_fd()
        if not self.is_dir:
            raise UnsafePathError(f"proof reference is a regular file, not a directory: {self.rel!r}")
        parts = relative_parts(rel, allow_glob=False)
        dir_fd = _walk(fd, parts[:-1], create=False)
        try:
            child_rel = f"{self.rel}/{'/'.join(parts)}"
            child_fd, info = _open_proof_entry(dir_fd, parts[-1], child_rel)
        finally:
            os.close(dir_fd)
        return ProofRef(child_fd, child_rel, info)


def open_proof_ref(root: str | PurePath, ref: str | PurePath) -> ProofRef:
    """Open a literal proof reference inside ``root`` as a descriptor-pinned ``ProofRef``.

    Replaces glob-based and pathname-returning proof lookup: no wildcards, no
    ``..``, no symlinks, and no unpinned ``Path`` handoff between check and use.
    """
    parts = relative_parts(ref, allow_glob=False)
    root_fd = open_root(root)
    try:
        dir_fd = _walk(root_fd, parts[:-1], create=False)
    finally:
        os.close(root_fd)
    try:
        fd, info = _open_proof_entry(dir_fd, parts[-1], os.fspath(ref))
    finally:
        os.close(dir_fd)
    return ProofRef(fd, "/".join(parts), info)


def read_proof_ref(
    root: str | PurePath,
    ref: str | PurePath,
    *,
    max_bytes: int = _MAX_PROOF_READ_BYTES,
) -> bytes:
    """Read a literal regular-file proof reference inside ``root`` while descriptors stay pinned."""
    with open_proof_ref(root, ref) as handle:
        return handle.read_bytes(max_bytes=max_bytes)
