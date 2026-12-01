"""Plugin data migrations: discovery, ordering, failure, dry-run, reset."""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_migrations as migrations

PLUGIN = "demo_migrations"


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    plugin_dir = tmp_path / "usr" / "plugins" / PLUGIN
    (plugin_dir / "migrations").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(f"name: {PLUGIN}\n", encoding="utf-8")
    return tmp_path


def _write_migration(base: Path, filename: str, body: str) -> Path:
    path = base / "usr" / "plugins" / PLUGIN / "migrations" / filename
    path.write_text(body, encoding="utf-8")
    return path


def _marker_body(base: Path, name: str, migration_id: str | None = None) -> str:
    marker = base / "data" / f"{name}.txt"
    header = f"MIGRATION_ID = {migration_id!r}\n" if migration_id else ""
    return (
        header
        + "from pathlib import Path\n"
        + "def apply():\n"
        + f"    Path({str(marker)!r}).parent.mkdir(parents=True, exist_ok=True)\n"
        + f"    Path({str(marker)!r}).write_text({name!r}, encoding='utf-8')\n"
    )


def _state_file(base: Path) -> Path:
    return base / "usr" / "state" / "plugin_migrations.json"


def _recorded(base: Path) -> list[str]:
    path = _state_file(base)
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data[PLUGIN]["applied"])


def test_discovery_falls_back_to_filename_stem(state):
    _write_migration(state, "001_named.py", _marker_body(state, "named", "add_widgets"))
    _write_migration(state, "002_plain.py", _marker_body(state, "plain"))

    found = migrations.discover(PLUGIN)

    assert [item.id for item in found] == ["add_widgets", "002_plain"]
    assert [item.path.name for item in found] == ["001_named.py", "002_plain.py"]
    assert migrations.pending(PLUGIN) == ["add_widgets", "002_plain"]


def test_run_applies_all_and_records_state(state):
    _write_migration(
        state, "001_one.py",
        "MIGRATION_ID = '001_one'\n"
        "from pathlib import Path\n"
        f"def apply():\n    Path({str(state / 'data')!r}).mkdir(parents=True, exist_ok=True)\n"
        f"    Path({str(state / 'data' / '001.txt')!r}).write_text('1', encoding='utf-8')\n",
    )
    _write_migration(
        state, "002_two.py",
        "MIGRATION_ID = '002_two'\n"
        "from pathlib import Path\n"
        f"def apply():\n    (Path({str(state / 'data')!r}) / '002.txt').write_text('2', encoding='utf-8')\n",
    )

    result = migrations.run(PLUGIN)

    assert result["applied"] == ["001_one", "002_two"]
    assert result["failed"] == []
    assert result["skipped"] == []
    assert result["pending"] == []
    assert (state / "data" / "001.txt").read_text(encoding="utf-8") == "1"
    assert (state / "data" / "002.txt").read_text(encoding="utf-8") == "2"
    assert _recorded(state) == ["001_one", "002_two"]
    entry = json.loads(_state_file(state).read_text(encoding="utf-8"))[PLUGIN]
    assert entry["updated_at"]
    assert migrations.pending(PLUGIN) == []


def test_second_run_is_a_noop(state):
    _write_migration(state, "001_one.py", _marker_body(state, "one", "001_one"))
    migrations.run(PLUGIN)
    (state / "data" / "one.txt").unlink()

    result = migrations.run(PLUGIN)

    assert result["applied"] == []
    assert result["skipped"] == ["001_one"]
    assert result["failed"] == []
    assert not (state / "data" / "one.txt").exists()


def test_failure_stops_run_and_records_only_successes(state):
    _write_migration(state, "001_ok.py", _marker_body(state, "ok", "001_ok"))
    _write_migration(
        state, "002_bad.py",
        "MIGRATION_ID = '002_bad'\ndef apply():\n    raise RuntimeError('boom')\n",
    )
    _write_migration(state, "003_later.py", _marker_body(state, "later", "003_later"))

    result = migrations.run(PLUGIN)

    assert result["applied"] == ["001_ok"]
    assert result["skipped"] == ["003_later"]
    assert [item["id"] for item in result["failed"]] == ["002_bad"]
    assert "RuntimeError: boom" in result["failed"][0]["error"]
    assert result["pending"] == ["002_bad", "003_later"]
    assert _recorded(state) == ["001_ok"]
    assert not (state / "data" / "later.txt").exists()


def test_dry_run_executes_nothing(state):
    _write_migration(state, "001_one.py", _marker_body(state, "one", "001_one"))
    _write_migration(state, "002_two.py", _marker_body(state, "two", "002_two"))

    result = migrations.run(PLUGIN, dry_run=True)

    assert result["dry_run"] is True
    assert result["applied"] == []
    assert result["pending"] == ["001_one", "002_two"]
    assert not (state / "data" / "one.txt").exists()
    assert not (state / "data" / "two.txt").exists()
    assert _recorded(state) == []


def test_reset_allows_rerun(state):
    _write_migration(state, "001_one.py", _marker_body(state, "one", "001_one"))
    migrations.run(PLUGIN)
    (state / "data" / "one.txt").unlink()

    forgotten = migrations.reset(PLUGIN)
    assert forgotten["removed"] == ["001_one"]
    assert migrations.pending(PLUGIN) == ["001_one"]

    again = migrations.run(PLUGIN)
    assert again["applied"] == ["001_one"]
    assert (state / "data" / "one.txt").read_text(encoding="utf-8") == "one"


def test_reset_single_migration(state):
    _write_migration(state, "001_one.py", _marker_body(state, "one", "001_one"))
    _write_migration(state, "002_two.py", _marker_body(state, "two", "002_two"))
    migrations.run(PLUGIN)

    forgotten = migrations.reset(PLUGIN, "001_one")

    assert forgotten["removed"] == ["001_one"]
    assert forgotten["applied"] == ["002_two"]
    assert migrations.pending(PLUGIN) == ["001_one"]


def test_missing_plugin_and_missing_dir_are_fail_open(state):
    assert migrations.discover("does_not_exist") == []
    assert migrations.pending("does_not_exist") == []
    assert migrations.run("does_not_exist") == {
        "applied": [],
        "skipped": [],
        "failed": [],
        "pending": [],
        "dry_run": False,
    }

    plugin_dir = state / "usr" / "plugins" / "no_migrations"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: no_migrations\n", encoding="utf-8")
    assert migrations.discover("no_migrations") == []
    assert migrations.run("no_migrations")["applied"] == []
