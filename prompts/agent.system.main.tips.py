from helpers.files import VariablesPlugin
from helpers import settings
from helpers import projects
from helpers import runtime
from helpers import files
from typing import Any

class WorkdirPath(VariablesPlugin):
    def get_variables(
        self, file: str, backup_dirs: list[str] | None = None, **kwargs
    ) -> dict[str, Any]:
        # A chat that belongs to a project must be told to write inside that
        # project's folder. Without this branch the prompt always named
        # settings.workdir_path, so project chats wrote to the global workdir
        # while their own workspace stayed empty (measured: three German-review
        # chats in the Personal project wrote 1798 files to usr/workdir and
        # nothing into usr/projects/Personal/workspace).
        agent = kwargs.get("_agent")
        if agent is not None and getattr(agent, "context", None):
            try:
                project_name = projects.get_context_project_name(agent.context)
            except Exception:
                project_name = None
            if project_name:
                try:
                    folder = projects.get_project_folder(project_name)
                except Exception:
                    folder = ""
                if folder:
                    try:
                        if runtime.is_development():
                            folder = files.normalize_a0_path(folder)
                    except Exception:
                        pass
                    return {"workdir_path": folder}

        set = settings.get_settings_for_prompt()
        return {"workdir_path": set["workdir_path"]}
        
