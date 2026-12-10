"""The "agent is working" flag must settle when the turn ends.

`Log.set_progress(..., active=True)` is the default for EVERY logged item, and
plugins emit informational steps from their own `monologue_end` hook (LCM turn
node, skill evidence, memory distill). So the flag is re-armed during post-turn
work and stays True afterwards: the WebUI never settles the step badge on END,
the final duration never renders, and the composer keeps claiming progress.

The fix lives in `agent.py`: reset the flag in the `finally` block, after
`monologue_end` extensions have run. Nothing can overtake that position.

Note what is deliberately NOT tested here: a `Log`-level guard keyed on
`ctx.is_running()`. That was tried and reverted -- `is_running()` is
`task.is_alive()`, and `monologue_end` is itself gated on the task being alive,
so such a guard is always true exactly where it would need to be false. It is a
no-op against this bug, and asserting it here would encode a false fix.
"""

from __future__ import annotations

from helpers.log import Log


class _Task:
    def __init__(self, alive: bool) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


class _Ctx:
    """Minimal AgentContext surface used by Log.log / set_progress."""

    streaming_agent = None
    number = 0
    id = "progress-flag-test"

    def __init__(self, alive: bool = True) -> None:
        self.task = _Task(alive)

    def is_running(self) -> bool:
        return bool(self.task and self.task.is_alive())


def test_live_turn_reports_progress():
    log = Log()
    log.context = _Ctx(alive=True)

    log.log("agent", "Calling model")
    assert log.progress_active is True, "a live turn must report progress"

    log.log("agent", "Building prompt")
    assert log.progress == "Building prompt", "live progress text must advance"


def test_post_turn_step_re_arms_the_flag_which_is_why_the_reset_exists():
    """Documents the bug's mechanism, so the agent.py fix has a stated reason.

    A post-turn info step DOES re-arm the flag -- that is upstream behaviour and
    is not itself the bug. The bug is that nothing clears it afterwards.
    """
    log = Log()
    log.context = _Ctx(alive=True)
    log.set_initial_progress()
    assert log.progress_active is False

    log.log("info", "LCM turn node")
    assert log.progress_active is True, "any heading re-arms the flag (upstream)"


def test_explicit_reset_clears_the_flag_after_post_turn_work():
    """This is the half that ships: `agent.py` resets after monologue_end."""
    log = Log()
    log.context = _Ctx(alive=True)

    log.log("info", "LCM turn node")
    assert log.progress_active is True

    # What agent.py's finally does once every monologue_end hook has returned.
    log.set_initial_progress()

    assert log.progress_active is False, "the turn must read as finished"
    assert log.progress == "Waiting for input"
