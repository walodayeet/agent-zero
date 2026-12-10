"""Web search CLI: python -m plugins._searxng.search QUERY (or --status)."""
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from filelock import FileLock, Timeout
from helpers.sandbox import SandboxError, SandboxMount, get_manager

NAME = 'service-searxng'
PLUGIN = Path(__file__).resolve().parent
SUPPORT = PLUGIN.parent / '_sandboxing' / 'sandbox'
NOTICE = 'Preparing search sandbox. First use may take a little while to install dependencies.'

# Bare-metal hosts have no PRoot runtime, so the sandbox guest above cannot run.
# There the CLI queries SearXNG directly: SEARXNG_URL when set (see
# run-baremetal.sh), otherwise the container default, with DuckDuckGo as the last
# resort (it rate-limits aggressively on shared IPs).
DEFAULT_SEARXNG_URLS = ('http://localhost:55510/search',)
SEARXNG_TIMEOUT = 8


def searxng_url() -> str:
    return os.environ.get('SEARXNG_URL', '').strip()


def _candidate_urls() -> list[str]:
    urls: list[str] = []
    configured = searxng_url()
    if configured:
        urls.append(configured)
    for url in DEFAULT_SEARXNG_URLS:
        if url not in urls:
            urls.append(url)
    return urls


def sandbox_available(manager) -> bool:
    """False only when the PRoot runtime backing every sandbox is provably missing."""
    try:
        from plugins._sandboxing.helpers import bootstrap
    except ImportError:
        return True
    config = getattr(manager, 'config', None)
    proot = getattr(config, 'proot', None) if config is not None else None
    if proot is None:
        return True
    return bootstrap.ready(proot)


def direct_search(query) -> dict:
    """Search without a sandbox: on this host, against SearXNG over HTTP."""
    import urllib.error
    import urllib.parse
    import urllib.request

    if not isinstance(query, str) or not query.strip() or len(query) > 8192:
        raise ValueError('Search query must contain between 1 and 8192 characters')
    errors = []
    for url in _candidate_urls():
        try:
            body = urllib.parse.urlencode({'q': query, 'format': 'json'}).encode()
            with urllib.request.urlopen(url, data=body, timeout=SEARXNG_TIMEOUT) as response:
                payload = json.loads(response.read().decode('utf-8', 'replace'))
            if isinstance(payload, dict) and payload.get('results'):
                payload.setdefault('source', url)
                return payload
        except (OSError, ValueError, urllib.error.URLError) as exc:
            errors.append(f'{url}: {exc}')
    try:
        return _duckduckgo(query)
    except Exception as exc:  # noqa: BLE001 - every engine failed; report them all
        errors.append(f'duckduckgo: {exc}')
    return {'results': [], 'error': '; '.join(errors)}


def _duckduckgo(query: str) -> dict:
    from duckduckgo_search import DDGS

    with DDGS() as ddgs:
        items = list(ddgs.text(query, safesearch='off', timelimit='y', max_results=10) or [])
    results = [
        {
            'title': str(item.get('title') or ''),
            'url': str(item.get('href') or item.get('url') or ''),
            'content': str(item.get('body') or item.get('content') or ''),
        }
        for item in items
    ]
    return {'results': results, 'source': 'duckduckgo'}


def _paths(manager):
    directory = manager.config.instances_dir / '.searxng-cli'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(directory / 'lock'), directory / 'status.json'


def _read_status(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {'state': 'idle'}


def _write_status(path, state, message):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps({'state': state, 'message': message, 'updated_at': time.time()}))
    temporary.replace(path)


def status(manager):
    lock, path = _paths(manager)
    try:
        with lock.acquire(timeout=0):
            result = _read_status(path)
            if result['state'] not in ('idle', 'error'):
                result = {'state': 'interrupted', 'message': 'Previous call ended; the next query will retry setup.'}
            return {**result, 'busy': False}
    except Timeout:
        return {**_read_status(path), 'busy': True}


@contextmanager
def locked(manager):
    lock, path = _paths(manager)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        print('Waiting for search sandbox: ' + json.dumps(status(manager)), file=sys.stderr, flush=True)
        lock.acquire(timeout=2100)
    try:
        yield path
    finally:
        lock.release()


def _execute(manager, argv, timeout):
    result = manager.exec(NAME, argv, timeout=timeout)
    if result.exit_code:
        raise SandboxError((result.stderr or result.stdout or f'Guest exited {result.exit_code}')[-6000:])
    return result.stdout


def search(query, manager):
    if not isinstance(query, str) or not query.strip() or len(query) > 8192:
        raise ValueError('Search query must contain between 1 and 8192 characters')
    with locked(manager) as state:
        _write_status(state, 'starting', NOTICE)
        print(NOTICE, file=sys.stderr, flush=True)
        exists = (manager.config.instances_dir / NAME / 'metadata.json').is_file()
        mounts = [SandboxMount(PLUGIN, '/plugin'), SandboxMount(SUPPORT, '/worker')]
        try:
            try:
                if exists:
                    manager.stop(NAME)
                    manager.set_command(NAME, [])
                    manager.set_mounts(NAME, mounts)
                    manager.start(NAME)
                else:
                    manager.create(NAME, sandbox_type='permanent', service=True, share_usr=False, mounts=mounts)
                    exists = True
                fingerprint = hashlib.sha256(b'\0'.join(path.read_bytes() for path in (
                    PLUGIN / 'sandbox/install.sh', PLUGIN / 'sandbox/requirements.txt', SUPPORT / 'constraints.txt',
                ))).hexdigest()
                try:
                    installed = manager.read_file(NAME, 'var/lib/a0-worker/installed').strip()
                except (OSError, SandboxError):
                    installed = ''
                if installed != fingerprint:
                    _write_status(state, 'installing', 'Installing SearXNG in image Python; concurrent queries wait.')
                    _execute(manager, ['sh', '/plugin/sandbox/setup.sh', fingerprint], 1800)
                # shortcut: each CLI call imports SearXNG anew; use a persistent worker if query volume warrants it.
                _write_status(state, 'searching', 'Searching the web')
                result = json.loads(_execute(manager, ['python', '/plugin/sandbox/search.py', query], 60))
                if not isinstance(result, dict) or not isinstance(result.get('results'), list):
                    raise ValueError('SearXNG returned an invalid search response')
            finally:
                if exists:
                    manager.stop(NAME)
        except BaseException:
            _write_status(state, 'error', 'Search failed or interrupted; see command output and retry to resume setup.')
            raise
        _write_status(state, 'idle', 'Search finished; installation retained for the next query.')
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('query', nargs='?')
    parser.add_argument('--status', action='store_true', help='Show current setup/query status without waiting or starting a sandbox')
    args = parser.parse_args(argv)
    if (args.status and args.query is not None) or (not args.status and not args.query):
        parser.error('provide a query or --status')
    from helpers import dotenv
    dotenv.load_dotenv()
    try:
        manager = get_manager()
        if args.status:
            result = status(manager)
        elif sandbox_available(manager):
            result = search(args.query, manager)
        else:
            print(
                'No PRoot runtime on this host; querying SEARXNG_URL directly.',
                file=sys.stderr,
                flush=True,
            )
            result = direct_search(args.query)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    except (SandboxError, OSError, ValueError, Timeout) as exc:
        print(json.dumps({'error': str(exc)}), flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI contract: JSON error, never a traceback
        print(json.dumps({'error': str(exc)}), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
