"""Run the existing document index in a separate, directory-scoped Linux child."""

import asyncio
import json
from pathlib import Path
import sys
import threading


_MAX_FRAME = 32 * 1024 * 1024
_MAX_INDEX_FILE = 64 * 1024 * 1024
_TIMEOUT = 25
_SLOTS = threading.BoundedSemaphore(4)


class NativeIndexUnavailable(RuntimeError):
    """The native document index could not complete an isolated operation."""


async def call_native_index(directory: Path, request: dict | None):
    if not _SLOTS.acquire(blocking=False):
        raise ValueError("Native Document Query index is busy")
    try:
        data = b"" if request is None else json.dumps(request, allow_nan=False).encode()
        if len(data) > _MAX_FRAME:
            raise ValueError("Native Document Query index request is too large")
        return await _exchange_index(directory, data)
    finally:
        _SLOTS.release()


async def _exchange_index(directory: Path, data: bytes):
    proc = None
    try:
        async with asyncio.timeout(_TIMEOUT):
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", str(Path(__file__).resolve()), cwd=directory,
                env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}, close_fds=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            ))
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                proc = await spawn
                raise
            if await proc.stdout.readexactly(1) != b"\x01":
                raise NativeIndexUnavailable("Native document index readiness failed")
            proc.stdin.write(data)
            await proc.stdin.drain()
            proc.stdin.close()
            size = int.from_bytes(await proc.stdout.readexactly(4), "big")
            if size > _MAX_FRAME:
                raise NativeIndexUnavailable("Native document index response exceeds its output limit")
            payload = await proc.stdout.readexactly(size)
            if await proc.stdout.read(1) or await proc.wait():
                raise NativeIndexUnavailable("Native document index returned an invalid response")
            return json.loads(payload)
    except (OSError, TimeoutError, ValueError, asyncio.IncompleteReadError) as exc:
        raise NativeIndexUnavailable("Native document index could not complete its isolated operation") from exc
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain bounded asyncio buffers so subprocess.wait can finish after a stopped child.
            while await proc.stdout.read(65536):
                pass
            await proc.wait()


def _restrict_index(directory: Path) -> None:
    import ctypes as c
    import errno
    import os
    import resource

    if not (sys.platform == "linux" and os.uname().machine == "x86_64"):
        raise RuntimeError("Native document index requires Linux x86-64")
    limits = {resource.RLIMIT_CORE: 0, resource.RLIMIT_AS: 1024**3, resource.RLIMIT_CPU: 20,
              resource.RLIMIT_FSIZE: _MAX_INDEX_FILE, resource.RLIMIT_NOFILE: 32}
    for kind, limit in limits.items():
        _, hard = resource.getrlimit(kind)
        actual = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
        resource.setrlimit(kind, (actual, actual))
    libc = c.CDLL(None, use_errno=True)
    sec = c.CDLL("libseccomp.so.2")
    _scope_index_files(c, os, libc, directory)
    _filter_index_syscalls(c, errno, sec)


def _scope_index_files(c, os, libc, directory: Path) -> None:
    class PathRule(c.Structure):
        _pack_ = 1
        _fields_ = [("rights", c.c_uint64), ("parent_fd", c.c_int)]

    def checked(result):
        if result < 0:
            raise OSError(c.get_errno(), "Could not restrict native document index files")
        return result

    # landlock_create_ruleset/restrict_self/add_rule for the x86-64 ABI.
    if checked(libc.syscall(444, 0, 0, 1)) < 3:
        raise RuntimeError("Native document index requires Landlock ABI 3 or newer")
    rights = c.c_uint64((1 << 15) - 1)  # ABI 3 includes truncation.
    ruleset = checked(libc.syscall(444, c.byref(rights), c.sizeof(rights), 0))
    try:
        directory_fd = os.open(directory, os.O_PATH | os.O_CLOEXEC | os.O_DIRECTORY)
        try:
            # Only SQLite's private DB/journal read, write, remove, create and truncate.
            allowed = (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 8) | (1 << 14)
            rule = PathRule(allowed, directory_fd)
            checked(libc.syscall(445, ruleset, 1, c.byref(rule), 0))
            checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
            checked(libc.syscall(446, ruleset, 0))
        finally:
            os.close(directory_fd)
    finally:
        os.close(ruleset)


def _filter_index_syscalls(c, errno, sec) -> None:
    sec.seccomp_init.argtypes = [c.c_uint32]
    sec.seccomp_init.restype = c.c_void_p
    sec.seccomp_attr_set.argtypes = [c.c_void_p, c.c_int, c.c_uint32]
    sec.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    sec.seccomp_rule_add.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint]
    sec.seccomp_load.argtypes = [c.c_void_p]
    sec.seccomp_release.argtypes = [c.c_void_p]
    ctx = sec.seccomp_init(0x00050000 | errno.EPERM)
    if not ctx:
        raise RuntimeError("Could not initialize native document index seccomp policy")
    try:
        if sec.seccomp_attr_set(ctx, 4, 1) != 0:  # SCMP_FLTATR_CTL_TSYNC
            raise RuntimeError("Could not restrict all native document index threads")
        # SQLite's file access is constrained by Landlock. No sockets, child processes,
        # process inspection, descriptor passing, or namespace syscalls are allowed.
        allowed = (
            "read write close fstat newfstatat lseek pread64 pwrite64 openat unlink unlinkat "
            "access faccessat faccessat2 readlink readlinkat fcntl ftruncate fdatasync fsync getcwd "
            "mmap mprotect munmap mremap brk madvise futex clock_gettime nanosleep getrandom "
            "rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack getpid gettid getuid geteuid "
            "getgid getegid sched_yield exit exit_group"
        )
        for name in allowed.split():
            number = sec.seccomp_syscall_resolve_name(name.encode())
            if number < 0 or sec.seccomp_rule_add(ctx, 0x7FFF0000, number, 0) != 0:
                raise RuntimeError("Could not configure native document index seccomp policy")
        if sec.seccomp_load(ctx) != 0:
            raise RuntimeError("Could not load native document index seccomp policy")
    finally:
        sec.seccomp_release(ctx)


def _index_child() -> None:
    # Only this trusted child imports FAISS/SQLite. The parser never receives the index directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    import faiss
    from plugins._document_query.sandbox.index import handle

    directory = Path.cwd()
    faiss.omp_set_num_threads(1)
    _restrict_index(directory)
    out = sys.stdout.buffer
    out.write(b"\x01")
    out.flush()
    data = sys.stdin.buffer.read(_MAX_FRAME + 1)
    if len(data) > _MAX_FRAME:
        raise ValueError("Native document index request exceeds frame limit")
    result = handle(json.loads(data), directory) if data else None
    encoded = json.dumps(result, allow_nan=False).encode()
    if len(encoded) > _MAX_FRAME:
        raise ValueError("Native document index response exceeds frame limit")
    out.write(len(encoded).to_bytes(4, "big"))
    out.write(encoded)


if __name__ == "__main__":
    _index_child()
