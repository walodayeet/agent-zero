"""Nested path scopes must not destroy an enclosing scope.

`prepare_prompt` opens a scope for the whole build while `get_system_prompt`
opens and closes its own through the start/end hooks. With unconditional
set/clear the inner `end` wiped the outer scope, so every later hook resolved
paths from disk again (~1.1 s per cold turn for RecallRelevantSkills).
"""

from helpers import subagents


def test_inner_scope_does_not_clobber_outer_scope():
    subagents.begin_path_scope()
    outer = subagents._path_scope_var.get()
    assert outer is not None
    outer["probe"] = ["cached"]

    subagents.begin_path_scope()
    subagents.end_path_scope()

    assert subagents._path_scope_var.get() is outer
    assert subagents._path_scope_var.get()["probe"] == ["cached"]

    subagents.end_path_scope()
    assert subagents._path_scope_var.get() is None


def test_context_manager_nests_with_begin_end():
    with subagents.path_scope():
        subagents._path_scope_var.get()["a"] = [1]
        with subagents.path_scope():
            pass
        assert subagents._path_scope_var.get() == {"a": [1]}
    assert subagents._path_scope_var.get() is None


def test_unbalanced_end_does_not_go_negative():
    subagents.end_path_scope()
    subagents.end_path_scope()
    assert subagents._path_scope_depth.get() == 0
    assert subagents._path_scope_var.get() is None
