"""A parent cycle must not hide projects.

`tree()` collects roots by "parent is missing or not itself", so a cycle
(A -> B -> A) yields NO roots and every project in the cycle vanished from the
sidebar. `walk`'s `path` guard only stopped the recursion.
"""

from usr.plugins.a0_nested_projects.helpers import tree as tree_helper


def test_cycle_does_not_drop_projects(monkeypatch):
    projects = {
        "alpha": {"name": "alpha", "title": "Alpha"},
        "beta": {"name": "beta", "title": "Beta"},
        "solo": {"name": "solo", "title": "Solo"},
    }
    parents = {"alpha": "beta", "beta": "alpha", "solo": None}

    monkeypatch.setattr(
        tree_helper.projects,
        "get_active_projects_list",
        lambda: list(projects.values()),
    )
    monkeypatch.setattr(tree_helper, "parent_of", lambda name: parents.get(name))

    rows = tree_helper.tree()
    names = [row["name"] for row in rows]

    assert set(names) == set(projects), "every project must still be listed"
    assert len(names) == len(set(names)), "no project may be emitted twice"


def test_self_parent_is_treated_as_a_root(monkeypatch):
    projects = {"solo": {"name": "solo", "title": "Solo"}}
    monkeypatch.setattr(
        tree_helper.projects,
        "get_active_projects_list",
        lambda: list(projects.values()),
    )
    monkeypatch.setattr(tree_helper, "parent_of", lambda name: name)

    rows = tree_helper.tree()
    assert [row["name"] for row in rows] == ["solo"]
    assert rows[0]["depth"] == 0
