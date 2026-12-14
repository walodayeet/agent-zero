"""Install the core runtime for source-updated instances; ready images do no work."""
from pathlib import Path
import fcntl
import os
import shutil
import subprocess


def ready(executable: Path) -> bool:
    if not executable.is_file():
        return False
    result = subprocess.run([str(executable), '--version'], capture_output=True, timeout=5, text=True)
    return result.returncode == 0 and 'A0-COW-3' in result.stdout


def acl_available() -> bool:
    """True when sandbox bindings can set POSIX ACLs on this host."""
    return shutil.which('setfacl') is not None


def installable(executable: Path) -> bool:
    """True when ensure() can install this runtime in place.

    Side-effect free on purpose: destination discovery must not trigger an
    installation, but a supported root host whose default runtime is not built
    yet still counts as available because the first sandbox creation installs it
    (including the acl package). The recipe is Debian/Ubuntu-only, so apt-get
    must exist; no subprocess or package command runs here.
    """
    if executable != Path('/usr/local/bin/a0-proot') or os.geteuid() != 0:
        return False
    if shutil.which('apt-get') is None:
        return False
    recipe = Path(__file__).resolve().parents[3] / 'docker/sandbox/proot/install.sh'
    return recipe.is_file()


def usable(executable: Path) -> bool:
    """True when sandboxes can run now or after the supported lazy install.

    A ready binary without setfacl is not usable: ensure() returns early for a
    ready runtime, so it cannot repair the missing acl tools.
    """
    if ready(executable):
        return acl_available()
    return installable(executable)


def ensure(executable: Path) -> None:
    if ready(executable):
        return
    if not installable(executable):
        raise RuntimeError(f'Install the A0 PRoot CoW runtime at {executable}')
    fd = os.open('/var/lock/a0-proot-install.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ready(executable):
            return
        recipe = Path(__file__).resolve().parents[3] / 'docker/sandbox/proot/install.sh'
        subprocess.run(['sh', str(recipe)], check=True, timeout=600)
        if not ready(executable):
            raise RuntimeError('PRoot installation did not produce the required CoW runtime')
