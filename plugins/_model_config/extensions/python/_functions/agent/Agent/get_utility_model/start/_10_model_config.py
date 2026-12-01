from helpers.extension import Extension
from plugins._model_config.helpers.model_config import build_utility_model


class UtilityModelProvider(Extension):
    def execute(self, data: dict = {}, **kwargs):
        if self.agent:
            purpose = data.get("kwargs", {}).get("purpose")
            args = data.get("args") or ()
            if not purpose and len(args) > 1:
                purpose = args[1]
            data["result"] = build_utility_model(self.agent, purpose=purpose)
