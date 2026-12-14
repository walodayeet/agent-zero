from helpers.socket_api import SocketHandler


class Ping(SocketHandler):
    async def process(self, input: dict) -> dict:
        result = {"message": "pong"}
        if input.get("work_counts") is not True:
            return result

        # This is a best-effort snapshot, not a quiescence or restart guarantee.
        # Read existing registries only: never hydrate contexts or start a scheduler.
        from agent import AgentContext, AgentContextType
        from helpers.task_runtime import parallel_work_counts
        from helpers.task_scheduler import TaskScheduler

        counts = {
            "ordinary_tasks": 0,
            "background_tasks": 0,
            "ordinary_turns": 0,
            "background_turns": 0,
            "active_background_jobs": 0,
            "pending_completion_wakes": 0,
            "active_completion_wakes": 0,
            "scheduler_claims": 0,
        }
        with AgentContext._contexts_lock:
            contexts = tuple(AgentContext._contexts.values())
        for context in contexts:
            kind = "background" if context.type == AgentContextType.BACKGROUND else "ordinary"
            if context.is_running():
                counts[f"{kind}_tasks"] += 1
            if getattr(context, "_turn_state", "ended") in ("pending", "active"):
                counts[f"{kind}_turns"] += 1
            for key, value in parallel_work_counts(context).items():
                counts[key] += value
        scheduler = TaskScheduler._instance
        if scheduler is not None:
            with scheduler._running_tasks_lock:
                counts["scheduler_claims"] = len(scheduler._running_deferred_tasks)
        result["work_counts"] = counts
        return result
