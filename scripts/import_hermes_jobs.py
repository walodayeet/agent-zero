#!/usr/bin/env python3
"""Import Hermes cron jobs into the Agent Zero scheduler.

Dry-run by default: prints the mapping and writes nothing. ``--write`` creates
A0 scheduled tasks (disabled unless ``--enable``), preserving the Hermes job id
in the task name suffix and recording the mapping in
``usr/scheduler/hermes_import.json``.

Jobs are skipped and reported when they cannot be expressed faithfully:

* schedules that are not cron (one-shot / interval kinds);
* ``deliver: discord:<id>`` targets — A0 has no Discord sender yet, so those
  need a delivery adapter before they can run here;
* ``deliver: origin`` targets — they belong to a specific Hermes chat, so pass
  ``--origin-context <a0-chat-id>`` to route them to one A0 chat.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _hermes_jobs(hermes_dir: Path) -> list[dict]:
    path = hermes_dir / "cron" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    jobs = data if isinstance(data, list) else data.get("jobs") or []
    return [job for job in jobs if isinstance(job, dict)]


def _hermes_timezone(hermes_dir: Path, fallback: str) -> str:
    try:
        import yaml

        config = yaml.safe_load((hermes_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        value = str(config.get("timezone") or "").strip()
        return value or fallback
    except Exception:
        return fallback


def _cron_parts(expr: str) -> dict | None:
    parts = str(expr or "").split()
    if len(parts) != 5:
        return None
    minute, hour, day, month, weekday = parts
    return {"minute": minute, "hour": hour, "day": day, "month": month, "weekday": weekday}


def _interval_parts(schedule: dict) -> tuple[dict | None, str]:
    """Approximate a Hermes interval schedule with the closest cron expression."""
    try:
        minutes = int(schedule.get("minutes") or 0)
    except (TypeError, ValueError):
        return None, "invalid interval"
    if minutes <= 0:
        return None, "invalid interval"
    if minutes < 60:
        return {"minute": f"*/{minutes}", "hour": "*", "day": "*", "month": "*", "weekday": "*"}, f"interval {minutes}m -> */{minutes} * * * *"
    if minutes % 60 == 0 and minutes < 1440:
        hours = minutes // 60
        if hours <= 23:
            return {"minute": "0", "hour": f"*/{hours}", "day": "*", "month": "*", "weekday": "*"}, f"interval {minutes}m -> 0 */{hours} * * *"
    if minutes % 1440 == 0:
        days = minutes // 1440
        if days == 7:
            return {"minute": "0", "hour": "0", "day": "*", "month": "*", "weekday": "0"}, f"interval {minutes}m -> 0 0 * * 0"
        if 1 <= days <= 31:
            return {"minute": "0", "hour": "0", "day": f"*/{days}", "month": "*", "weekday": "*"}, f"interval {minutes}m -> 0 0 */{days} * *"
    return None, f"unsupported interval {minutes}m"


def _prompt_for(job: dict) -> str:
    prompt = str(job.get("prompt") or "").strip()
    script = str(job.get("script") or "").strip()
    if not prompt and script:
        prompt = f"Run this script and report its output:\n{script}"
    skills = [str(s).strip() for s in (job.get("skills") or []) if str(s).strip()]
    if skills:
        prompt += "\n\nPreferred skills for this job: " + ", ".join(skills) + "."
    return prompt


def build_plan(jobs: list[dict], timezone: str, *, include_disabled: bool, origin_context: str, include_discord: bool) -> list[dict]:
    plan: list[dict] = []
    for job in jobs:
        if not job.get("enabled") and not include_disabled:
            continue
        name = str(job.get("name") or job.get("id") or "hermes-job")
        # Script jobs (no_agent / script runner) are not agent turns: importing
        # them would pay an LLM call to run something A0 cannot execute as a task.
        if job.get("no_agent") or str(job.get("script") or "").strip():
            plan.append(
                {
                    "hermes_id": str(job.get("id") or ""),
                    "name": name,
                    "deliver": str(job.get("deliver") or "local"),
                    "cron": (job.get("schedule") or {}).get("expr"),
                    "status": "script-job",
                    "reason": "no_agent/script job: keep on the Hermes script runner",
                }
            )
            continue
        schedule = job.get("schedule") or {}
        deliver = str(job.get("deliver") or "local")
        entry = {
            "hermes_id": str(job.get("id") or ""),
            "name": name,
            "deliver": deliver,
            "cron": (schedule or {}).get("expr"),
            "status": "ready",
            "reason": "",
        }
        kind = str(schedule.get("kind") or "")
        parts = _cron_parts(entry["cron"]) if kind == "cron" else None
        if parts is None and kind == "interval":
            parts, note = _interval_parts(schedule)
            if parts is not None:
                entry["reason"] = note
        if parts is None:
            entry.update(status="skip", reason=entry.get("reason") or f"unsupported schedule: {kind or 'missing'}")
            plan.append(entry)
            continue
        if deliver.startswith("discord:") and not include_discord:
            entry.update(status="needs-delivery", reason="no Discord sender in A0")
            plan.append(entry)
            continue
        if deliver == "origin" and not origin_context:
            entry.update(status="needs-context", reason="pass --origin-context <a0 chat id>")
            plan.append(entry)
            continue
        entry["schedule"] = parts
        entry["cron"] = " ".join(
            parts[key] for key in ("minute", "hour", "day", "month", "weekday")
        )
        entry["context_id"] = origin_context if deliver == "origin" else None
        entry["prompt"] = _prompt_for(job)
        plan.append(entry)
    return plan


def import_plan(plan: list[dict], timezone: str, *, enable: bool, tasks_path: Path) -> list[dict]:
    from helpers import files
    from helpers.task_scheduler import ScheduledTask, SchedulerTaskList, TaskSchedule, TaskState

    files._base_dir = str(PROJECT_ROOT)
    store = SchedulerTaskList.get()
    created: list[dict] = []
    for entry in plan:
        if entry.get("status") != "ready":
            continue
        schedule = TaskSchedule(**entry["schedule"], timezone=timezone)
        task = ScheduledTask.create(
            name=entry["name"],
            system_prompt="",
            prompt=entry["prompt"],
            schedule=schedule,
            context_id=entry.get("context_id"),
        )
        task.state = TaskState.IDLE if enable else TaskState.DISABLED
        asyncio.run(store.add_task(task))
        entry["a0_task_id"] = task.id
        created.append(entry)
    mapping = {
        "imported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "timezone": timezone,
        "tasks": [
            {
                "hermes_id": entry["hermes_id"],
                "a0_task_id": entry.get("a0_task_id", ""),
                "name": entry["name"],
                "cron": entry["cron"],
                "deliver": entry["deliver"],
                "status": entry["status"],
            }
            for entry in plan
        ],
    }
    tasks_path.parent.mkdir(parents=True, exist_ok=True)
    tasks_path.write_text(json.dumps(mapping, indent=2), encoding="utf-8")
    return created


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-dir", default=str(Path.home() / ".hermes"))
    parser.add_argument("--timezone", default="Asia/Ho_Chi_Minh")
    parser.add_argument("--all", action="store_true", help="include disabled Hermes jobs")
    parser.add_argument("--include-discord", action="store_true", help="also plan discord-delivered jobs")
    parser.add_argument("--origin-context", default="", help="A0 chat id that receives 'origin' jobs")
    parser.add_argument("--write", action="store_true", help="create the A0 tasks (default: dry run)")
    parser.add_argument("--enable", action="store_true", help="import as enabled instead of disabled")
    args = parser.parse_args()

    hermes_dir = Path(args.hermes_dir).expanduser()
    timezone = _hermes_timezone(hermes_dir, args.timezone)
    jobs = _hermes_jobs(hermes_dir)
    plan = build_plan(
        jobs,
        timezone,
        include_disabled=args.all,
        origin_context=args.origin_context,
        include_discord=args.include_discord,
    )

    print(f"Hermes jobs: {len(jobs)}  timezone: {timezone}  planned rows: {len(plan)}")
    print(f"{'status':16} {'cron':18} {'deliver':28} name")
    for entry in plan:
        print(f"{entry['status']:16} {str(entry['cron'] or '-'):18} {entry['deliver']:28} {entry['name'][:48]}")
        if entry.get("reason"):
            print(f"{'':16} ↳ {entry['reason']}")

    if not args.write:
        print("\nDry run: nothing written. Re-run with --write to create the tasks.")
        return 0

    tasks_path = PROJECT_ROOT / "usr" / "scheduler" / "hermes_import.json"
    created = import_plan(plan, timezone, enable=args.enable, tasks_path=tasks_path)
    print(f"\nCreated {len(created)} A0 task(s) ({'enabled' if args.enable else 'disabled'}); mapping: {tasks_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
