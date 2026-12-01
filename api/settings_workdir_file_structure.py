from typing import Any
from helpers.api import ApiHandler, Request, Response

from helpers import file_tree, files


class SettingsWorkdirFileStructure(ApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        raw_path = input.get("workdir_path", "")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return Response("workdir_path is required", status=400)
        workdir_path = files.get_abs_path_development(raw_path.strip())

        def _to_int(val: Any) -> int:
            try:
                return max(0, int(val or 0))
            except (TypeError, ValueError):
                return 0

        tree = str(
            file_tree.file_tree(
                workdir_path,
                max_depth=_to_int(input.get("workdir_max_depth")),
                max_files=_to_int(input.get("workdir_max_files")),
                max_folders=_to_int(input.get("workdir_max_folders")),
                max_lines=_to_int(input.get("workdir_max_lines")),
                ignore=str(input.get("workdir_gitignore", "") or ""),
                output_mode=file_tree.OUTPUT_MODE_STRING,
            )
        )

        if "\n" not in tree:
            tree += "\n # Empty"

        return {"data": tree}

    @classmethod
    def get_methods(cls) -> list[str]:
        return ["POST"]
