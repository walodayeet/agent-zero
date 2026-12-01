"""Lightweight memory path helpers.

Kept apart from ``memory.py`` so prompt hooks can resolve the configured memory
directory without importing LangChain/FAISS at module import time.
"""

from typing import Any

from helpers import files, plugins, projects


def abs_db_dir(memory_subdir: str) -> str:
    if memory_subdir.startswith("projects/"):
        from helpers.projects import get_project_meta

        return files.get_abs_path(get_project_meta(memory_subdir[9:]), "memory")
    return files.get_abs_path("usr/memory", memory_subdir)


def abs_knowledge_dir(knowledge_subdir: str, *sub_dirs: str) -> str:
    if knowledge_subdir.startswith("projects/"):
        from helpers.projects import get_project_meta

        return files.get_abs_path(
            get_project_meta(knowledge_subdir[9:]), "knowledge", *sub_dirs
        )
    if knowledge_subdir == "default":
        return files.get_abs_path("knowledge", *sub_dirs)
    if knowledge_subdir == "custom":
        return files.get_abs_path("usr/knowledge", *sub_dirs)
    return files.get_abs_path("usr/knowledge", knowledge_subdir, *sub_dirs)


def get_agent_memory_subdir(agent: Any) -> str:
    config = plugins.get_plugin_config("_memory", agent)
    if not config:
        return "default"
    if config.get("project_memory_isolation", True):
        project_name = projects.get_context_project_name(getattr(agent, "context", None))
        if project_name:
            return "projects/" + project_name
    return config.get("agent_memory_subdir", "") or "default"


def get_memory_subdir_abs(agent: Any) -> str:
    return abs_db_dir(get_agent_memory_subdir(agent))


def get_context_memory_subdir(context: Any) -> str:
    return get_agent_memory_subdir(context.get_agent())
