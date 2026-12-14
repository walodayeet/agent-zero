"""Bounded Linux document parsing in a fail-closed child process."""

import asyncio
import os
import platform
import sys
import threading

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_GATE = threading.BoundedSemaphore(1)


class NativeParserUnavailable(Exception):
    """The native document parser could not run safely."""


async def _run(content: bytes | None, mimetype: str, timeout: float) -> str:
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise NativeParserUnavailable("Native parser requires Linux x86-64")
    if mimetype not in ("text/plain", "application/pdf"):
        raise ValueError("Unsupported native document type")
    if content is not None and len(content) > MAX_INPUT_BYTES:
        raise ValueError("Document exceeds native parser input limit")

    async def execute():
        while not _GATE.acquire(blocking=False):
            await asyncio.sleep(0.05)
        process = None
        try:
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", os.path.abspath(__file__), mimetype,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd="/tmp",
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent",
                     "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
                close_fds=True, start_new_session=True,
            ))
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                process = await spawn
                raise
            if await process.stdout.readexactly(1) != b"R":
                raise NativeParserUnavailable("Native parser sandbox unavailable")
            if content is not None:
                process.stdin.write(content)
                await process.stdin.drain()
            process.stdin.close()
            output = bytearray()
            while True:
                data = await process.stdout.read(min(65536, MAX_OUTPUT_BYTES + 1 - len(output)))
                if not data:
                    break
                output.extend(data)
                if len(output) > MAX_OUTPUT_BYTES:
                    raise ValueError("Document exceeds native parser output limit")
            status = await process.wait()
            if status == 2:
                raise ValueError("Document could not be parsed")
            if status != 0:
                raise NativeParserUnavailable("Native parser failed")
            try:
                return output.decode("utf-8")
            except UnicodeDecodeError:
                raise NativeParserUnavailable("Native parser returned invalid output") from None
        except (OSError, asyncio.IncompleteReadError, BrokenPipeError) as exc:
            raise NativeParserUnavailable("Native parser sandbox unavailable") from exc
        finally:
            if process is not None:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, 9)
                    except ProcessLookupError:
                        pass
                while await process.stdout.read(65536):
                    pass
                await process.wait()
            _GATE.release()

    try:
        return await asyncio.wait_for(execute(), timeout)
    except TimeoutError:
        raise NativeParserUnavailable("Native parser timed out") from None


async def probe_native_parser() -> None:
    await _run(None, "text/plain", 15)


async def parse_native_document(content: bytes, mimetype: str, timeout: float) -> str:
    return await _run(content, mimetype, timeout)


def _child():
    import ctypes
    import encodings.charmap
    import encodings.cp1252
    import encodings.utf_16_be
    import encodings.utf_16_le
    import errno
    import io
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES))
    resource.setrlimit(resource.RLIMIT_NOFILE, (8, 8))
    from pypdf import PdfReader

    class Ruleset(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64)]

    class Compare(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_uint),
                    ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]

    libc = ctypes.CDLL(None, use_errno=True)
    sec = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Compare)]
    sec.seccomp_load.argtypes = [ctypes.c_void_p]
    sec.seccomp_release.argtypes = [ctypes.c_void_p]

    def check(rc):
        if rc < 0:
            raise OSError(ctypes.get_errno(), "sandbox setup failed")
        return rc

    check(libc.prctl(38, 1, 0, 0, 0))
    rules = Ruleset((1 << 13) - 1)
    fd = check(libc.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0))
    try:
        check(libc.syscall(446, fd, 0))
    finally:
        os.close(fd)
    ctx = sec.seccomp_init(0x00050000 | errno.EPERM)
    if not ctx:
        raise RuntimeError("seccomp unavailable")
    try:
        if sec.seccomp_attr_set(ctx, 4, 1) != 0:
            raise RuntimeError("seccomp thread synchronization failed")
        def allow(name, fd=None):
            nr = sec.seccomp_syscall_resolve_name(name.encode("ascii"))
            comparison = Compare(0, 4, fd, 0) if fd is not None else None
            rc = sec.seccomp_rule_add_array(ctx, 0x7fff0000, nr, 1 if comparison else 0,
                                             ctypes.byref(comparison) if comparison else None)
            if nr < 0 or rc != 0:
                raise RuntimeError("seccomp rule failed")

        for name in ("close", "fstat", "lseek", "mmap", "mprotect", "munmap", "mremap", "brk",
                     "madvise", "futex", "clock_gettime", "getrandom", "rt_sigaction", "rt_sigprocmask",
                     "rt_sigreturn", "sigaltstack", "getpid", "gettid", "sched_yield", "exit", "exit_group"):
            allow(name)
        allow("read", 0)
        allow("write", 1)
        if sec.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp load failed")
    finally:
        sec.seccomp_release(ctx)

    os.write(1, b"R")
    try:
        return _parse_locked(PdfReader, io)
    except Exception:
        return 2


def _parse_locked(PdfReader, io):
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        return 1
    if sys.argv[1] == "text/plain":
        output = data.decode("utf-8").encode("utf-8")
    elif sys.argv[1] == "application/pdf":
        reader = PdfReader(io.BytesIO(data), strict=True)
        parts = []
        size = 0
        for page in reader.pages:
            part = (page.extract_text() or "").encode("utf-8")
            size += len(part) + 1
            if size > MAX_OUTPUT_BYTES:
                return 1
            parts.append(part)
        output = b"\n".join(parts)
    else:
        return 1
    if len(output) > MAX_OUTPUT_BYTES:
        return 1
    view = memoryview(output)
    while view:
        view = view[os.write(1, view):]
    return 0


if __name__ == "__main__":
    try:
        result = _child()
    except BaseException:
        result = 1
    os._exit(result or 0)
