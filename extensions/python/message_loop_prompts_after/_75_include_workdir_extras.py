import asyncio

from helpers.extension import Extension
from agent import LoopData
from helpers import projects
from helpers import settings
from helpers import runtime
from helpers import file_tree
from helpers import files

from helpers import workdir_cache as _workdir_cache

# Kept as a name for the invalidator/tests; it is the shared cache object.
_TREE_CACHE = _workdir_cache.CACHE
_TREE_TTL_S = _workdir_cache.TTL_S
_root_signature = _workdir_cache.root_signature


async def _cached_tree(key: tuple, render, root: str = "") -> str:
    """Reuse a tree render while it is fresh, or while the root is unchanged."""
    hit = _workdir_cache.get(key, root)
    if hit is not None:
        return hit
    value = await render()
    _workdir_cache.put(key, value, root)
    return value


class IncludeWorkdirExtras(Extension):
    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return

        project_name = projects.get_context_project_name(self.agent.context)

        enabled = False
        max_depth = 0
        max_files = 0
        max_folders = 0
        max_lines = 0
        gitignore_raw = ""
        folder = ""
        file_structure = ""

        if project_name:
            project = projects.load_basic_project_data(project_name)
            enabled = project["file_structure"]["enabled"]
            
            if not enabled:
                return
            
            max_depth = project["file_structure"]["max_depth"]
            gitignore_raw = project["file_structure"]["gitignore"]

            folder = files.display_path(projects.get_project_folder(project_name))

            # The scan is synchronous and can take hundreds of ms on a large
            # project; keep it off the shared event loop.
            file_structure = await _cached_tree(
                ("project", project_name, max_depth),
                lambda: asyncio.to_thread(
                    projects.get_file_structure,
                    project_name,
                    output_mode=file_tree.OUTPUT_MODE_INDENT,
                ),
                root=projects.get_project_folder(project_name),
            )
        else:
            set = settings.get_settings_for_prompt()
            enabled = bool(set["workdir_show"])

            if not enabled:
                return
            
            max_depth = set["workdir_max_depth"]
            max_files = set["workdir_max_files"]
            max_folders = set["workdir_max_folders"]
            max_lines = set["workdir_max_lines"]
            gitignore_raw = set["workdir_gitignore"]

            folder = set["workdir_path"]
            scan_path = files.get_abs_path_development(folder)

            files.create_dir(scan_path)

            # Same for the default workdir scan; it may walk a large tree.
            async def _render_tree() -> str:
                return str(
                    await asyncio.to_thread(
                        file_tree.file_tree,
                        scan_path,
                        max_depth=max_depth,
                        max_files=max_files,
                        max_folders=max_folders,
                        max_lines=max_lines,
                        ignore=gitignore_raw,
                        output_mode=file_tree.OUTPUT_MODE_INDENT,
                    )
                )

            file_structure = await _cached_tree(
                (
                    "workdir",
                    str(scan_path),
                    max_depth,
                    max_files,
                    max_folders,
                    max_lines,
                    gitignore_raw,
                ),
                _render_tree,
                root=scan_path,
            )

        gitignore = cleanup_gitignore(gitignore_raw)

        file_structure_prompt = self.agent.read_prompt(
            "agent.extras.workdir_structure.md",
            max_depth=max_depth,
            gitignore=gitignore,
            folder=folder,
            file_structure=file_structure,
        )

        loop_data.extras_temporary["project_file_structure"] = file_structure_prompt


def cleanup_gitignore(gitignore_raw: str) -> str:
    """Process gitignore: split lines, strip, remove comments, remove empty lines."""
    gitignore_lines = []
    for line in gitignore_raw.split('\n'):
        # Strip whitespace
        line = line.strip()
        # Remove inline comments (everything after #)
        if '#' in line:
            line = line.split('#')[0].strip()
        # Keep only non-empty lines
        if line:
            gitignore_lines.append(line)
    
    return '\n'.join(gitignore_lines) if gitignore_lines else "nothing ignored"
