import sys
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import responses_tools, tool_policy


class FakeAgent:
    def __init__(self, prompt_root: Path, data=None):
        self.prompt_root = prompt_root
        self.data = data or {}
        self.config = SimpleNamespace(profile="default")
        self.context = SimpleNamespace(get_data=lambda *args, **kwargs: None)

    def read_prompt(self, file: str, **kwargs) -> str:
        prompt = (self.prompt_root / file).read_text(encoding="utf-8")
        for key, value in kwargs.items():
            prompt = prompt.replace("{{" + key + "}}", str(value))
        return prompt

    def get_data(self, key: str):
        return self.data.get(key)


def _write_prompt(prompt_root: Path, basename: str, content: str) -> None:
    (prompt_root / basename).write_text(content.strip() + "\n", encoding="utf-8")


def test_responses_function_tools_use_prompt_declared_names(monkeypatch, tmp_path):
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()
    _write_prompt(
        prompt_root,
        "agent.system.tool.code_exe.md",
        """
        ### code_execution_tool
        run terminal commands
        ```json
        {"tool_name": "code_execution_tool", "tool_args": {"runtime": "terminal"}}
        ```
        """,
    )
    _write_prompt(
        prompt_root,
        "agent.system.tool.memory.md",
        """
        ### memory
        durable memory operations with action dispatch
        - `action`: load, save, delete, or forget
        ```json
        {"tool_name": "memory", "tool_args": {"action": "load", "query": "responses naming"}}
        ```
        """,
    )
    _write_prompt(
        prompt_root,
        "agent.system.tool.call_sub.md",
        """
        ### call_subordinate
        delegate a subtask
        ```json
        {"tool_name": "call_subordinate", "tool_args": {"message": "inspect"}}
        ```
        """,
    )
    _write_prompt(
        prompt_root,
        "agent.system.tool.behavior.md",
        """
        ### behavior_adjustment
        update persistent behavioral rules
        """,
    )
    _write_prompt(
        prompt_root,
        "agent.system.tool.filename_only.md",
        "plain prompt with no declared callable name",
    )

    monkeypatch.setattr(
        responses_tools.subagents,
        "get_paths",
        lambda *args, **kwargs: [str(prompt_root)],
    )
    monkeypatch.setattr(
        responses_tools,
        "_include_local_tool_prompt",
        lambda agent, tool_name: True,
    )
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda agent: [])
    # Hermetic: a local usr/ tool-access policy must not change which prompt-declared
    # names this test asserts on (e.g. blocking local:call_subordinate here).
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: {"mode": "all"})
    monkeypatch.setattr(
        tool_policy,
        "resolve_tool",
        lambda agent, name, **kwargs: SimpleNamespace(allowed=True),
    )

    tools, name_map = responses_tools.build_responses_function_tools(
        FakeAgent(prompt_root)
    )

    names = {tool["name"] for tool in tools}
    assert {
        "code_execution_tool",
        "memory",
        "call_subordinate",
        "behavior_adjustment",
        "filename_only",
    } <= names
    assert not {"code_exe", "call_sub", "behavior"} & names
    assert name_map["code_execution_tool"] == "code_execution_tool"
    assert name_map["memory"] == "memory"
    assert name_map["call_subordinate"] == "call_subordinate"
    assert name_map["behavior_adjustment"] == "behavior_adjustment"
    assert name_map["filename_only"] == "filename_only"
    assert all(isinstance(tool["parameters"].get("properties"), dict) for tool in tools)


import pytest


@pytest.mark.asyncio
async def test_mcp_refresh_invalidates_native_schemas_within_turn(monkeypatch, tmp_path):
    from helpers import mcp_handler, projects

    monkeypatch.setenv("A0_PROMPT_CACHE", "1")
    monkeypatch.setattr(responses_tools.subagents, "get_paths", lambda *args, **kwargs: [])
    monkeypatch.setattr(responses_tools, "_vision_tool_prompt", lambda agent: "")
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: {"mode": "all"})
    monkeypatch.setattr(mcp_handler.settings, "get_settings", lambda: {})

    server = mcp_handler.MCPServerLocal({"name": "fixture", "command": "unused"})
    client = server._MCPServerLocal__client
    config = mcp_handler.MCPConfig(servers_list=[])
    config.servers = [server]
    other = mcp_handler.MCPServerLocal({"name": "fixture", "command": "unused"})
    other_client = other._MCPServerLocal__client
    other_config = mcp_handler.MCPConfig(servers_list=[])
    other_config.servers = [other]
    monkeypatch.setattr(projects, "get_context_project_name", lambda context: context.project)
    monkeypatch.setattr(mcp_handler.MCPConfig, "get_for_agent", lambda agent: other_config if agent.context.project == "other" else config)

    async def publish(target, field, kind, description):
        async def operation(*args, **kwargs):
            return ([{"name": "lookup", "description": description, "input_schema": {
                "type": "object", "properties": {field: {"type": kind}}, "required": [field]
            }}], "")
        monkeypatch.setattr(target, "_run_isolated_operation", operation)
        await target.update_tools()

    def agent(project="main"):
        result = FakeAgent(tmp_path)
        result.context.project = project
        result._turn_started = 1
        return result

    def lookup(subject):
        tools, _ = responses_tools.build_responses_function_tools(subject)
        return next((tool for tool in tools if tool["description"] in {"v1", "v2", "other"}), None)

    await publish(client, "query", "string", "v1")
    await publish(other_client, "local", "boolean", "other")
    current = agent()
    assert lookup(current)["parameters"]["required"] == ["query"]
    assert lookup(agent("other"))["parameters"]["required"] == ["local"]
    await publish(client, "record_id", "integer", "v2")
    for subject in (current, agent()):
        tool = lookup(subject)
        assert tool["description"] == "v2"
        assert tool["parameters"]["required"] == ["record_id"]
        assert tool["parameters"]["properties"]["record_id"]["type"] == "integer"
    responses_tools.clear_tool_cache()
    assert lookup(current)["description"] == "v2"
    current.context.project = "other"
    assert lookup(current)["description"] == "other"
    other.update({"disabled_tools": ["lookup"]})
    assert lookup(current) is None
    other.update({"disabled_tools": []})
    assert lookup(current)["description"] == "other"


@pytest.mark.asyncio
async def test_mcp_reconnect_failure_and_replacement(monkeypatch, tmp_path):
    from helpers import mcp_handler

    monkeypatch.setenv("A0_PROMPT_CACHE", "1")
    monkeypatch.setattr(responses_tools.subagents, "get_paths", lambda *args, **kwargs: [])
    monkeypatch.setattr(responses_tools, "_vision_tool_prompt", lambda agent: "")
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: {"mode": "all"})
    monkeypatch.setattr(mcp_handler.settings, "get_settings", lambda: {})
    config = mcp_handler.MCPConfig(servers_list=[])
    server = mcp_handler.MCPServerLocal({"name": "fixture", "command": "unused"})
    config.servers = [server]
    monkeypatch.setattr(mcp_handler.MCPConfig, "get_for_agent", lambda agent: config)
    agent = FakeAgent(tmp_path)
    agent._turn_started = 1

    async def publish(target, description):
        async def operation(*args, **kwargs):
            if description is None:
                raise RuntimeError("offline")
            return ([{"name": "lookup", "description": description, "input_schema": {"type": "object"}}], "")
        monkeypatch.setattr(target._MCPServerLocal__client, "_run_isolated_operation", operation)
        await target.initialize()

    def descriptions():
        return {tool["description"] for tool in responses_tools.build_responses_function_tools(agent)[0]}

    await publish(server, "v1")
    assert "v1" in descriptions()
    await publish(server, None)
    assert "v1" not in descriptions()
    await publish(server, "v2")
    assert "v2" in descriptions()
    replacement = mcp_handler.MCPServerLocal({"name": "fixture", "command": "unused"})
    await publish(replacement, "v3")
    # Same replacement protocol as global configuration publication.
    monkeypatch.setattr(mcp_handler.MCPConfig, "parse_config_string", classmethod(lambda cls, raw: []))
    monkeypatch.setattr(mcp_handler.MCPConfig, "_MCPConfig__instance", config)
    monkeypatch.setattr(mcp_handler.MCPConfig, "__init__", lambda self, servers_list, config_scope: (
        super(mcp_handler.MCPConfig, self).__init__(servers=[replacement], config_scope=config_scope)
    ))
    mcp_handler.MCPConfig.update("{}")
    assert "v3" in descriptions()


def test_project_publication_invalidates_inflight_turn_memo(monkeypatch):
    from helpers import mcp_handler, projects

    project = "fixture-project"
    version = ["v1"]
    monkeypatch.setattr(projects, "validate_project_name", lambda name: name)
    monkeypatch.setattr(projects, "load_project_mcp_servers", lambda name: version[0])
    monkeypatch.setattr(projects, "get_context_project_name", lambda context: project)
    monkeypatch.setattr(mcp_handler.settings, "get_settings", lambda: {})
    monkeypatch.setattr(mcp_handler.MCPConfig, "merge_config_strings", classmethod(lambda cls, global_config, project_config: ([{"version": project_config}], project_config)))
    monkeypatch.setattr(responses_tools, "_tool_schema_signature", lambda agent, policy: ("stable",))
    agent = FakeAgent(Path("."))
    agent._turn_started = 1
    observed = []

    def init(self, servers_list, config_scope):
        super(mcp_handler.MCPConfig, self).__init__()
        self.config_scope = config_scope
        mcp_handler._advance_mcp_definitions()
        if servers_list[0]["version"] == "v2":
            observed.append(responses_tools._turn_signature(agent, {}))

    monkeypatch.setattr(mcp_handler.MCPConfig, "__init__", init)
    mcp_handler.MCPConfig.clear_project_instances()
    mcp_handler.MCPConfig.get_project_instance(project)
    version[0] = "v2"
    mcp_handler.MCPConfig.get_project_instance(project)
    assert responses_tools._turn_signature(agent, {}) != observed[0]


def test_profile_change_invalidates_same_turn_signature(monkeypatch, tmp_path):
    agent = FakeAgent(tmp_path)
    agent._turn_started = 1
    monkeypatch.setattr(responses_tools, "_tool_schema_signature", lambda current, policy: (current.config.profile,))
    before = responses_tools._turn_signature(agent, {})
    agent.config.profile = "alternate"
    assert responses_tools._turn_signature(agent, {}) != before


@pytest.mark.asyncio
async def test_native_notification_schema_and_dispatch(monkeypatch):
    import json
    import pytest
    from agent import Agent, AgentConfig, AgentContext, AgentContextType, LoopData
    from helpers import extension, history
    from helpers.llm_result import LLMResult
    from helpers.log import Log
    from helpers.notification import NotificationPriority
    from jsonschema import Draft7Validator
    from plugins._tool_access.extensions.python.tool_execute_before._10_enforce_tool_policy import EnforceToolPolicy

    root = PROJECT_ROOT / "plugins/_notify_user"
    agent = object.__new__(Agent)
    agent.data = {}
    agent.context = SimpleNamespace(id="isolated", paused=False, log=Log(), type=AgentContextType.USER, get_data=lambda *args, **kwargs: None)
    agent.config = AgentConfig(profile="default", mcp_servers="")
    agent.loop_data = LoopData()
    agent.history = history.History(agent)
    agent.intervention = None
    agent.agent_name = "A0"
    agent.number = 0
    agent.read_prompt = lambda name, **kwargs: (root / "prompts" / name).read_text() if name.startswith("agent.system.tool.") else "sent"
    calls = []
    policy = {"mode": "custom", "default": "allow", "mcp_default": "allow", "allowed": [], "blocked": []}

    def paths(_agent, *parts, **kwargs):
        if parts == ("prompts",):
            return [str(root / "prompts")]
        if parts == ("tools",):
            return [str(root / "tools")]
        if parts == ("tools", "notify_user.py"):
            return [str(root / "tools/notify_user.py")]
        return []

    async def extensions(point, agent, **kwargs):
        if point == "tool_execute_before":
            await EnforceToolPolicy(agent).execute(**kwargs)

    monkeypatch.setattr(responses_tools.subagents, "get_paths", paths)
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda agent: [])
    monkeypatch.setattr(responses_tools, "_vision_tool_prompt", lambda agent: "")
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: dict(policy))
    monkeypatch.setattr(extension, "call_extensions_async", extensions)
    monkeypatch.setattr(AgentContext, "get_notification_manager", lambda: SimpleNamespace(add_notification=lambda **kw: calls.append(kw)))
    monkeypatch.setenv("A0_PARALLEL_TOOLS", "0")
    monkeypatch.setenv("A0_PROMPT_CACHE", "1")

    tools, names = responses_tools.build_responses_function_tools(agent)
    schema = next(tool["parameters"] for tool in tools if tool["name"] == "notify_user")
    validator = Draft7Validator(schema)
    assert "timeout" not in schema["properties"]
    agent.data[Agent.DATA_NAME_RESPONSES_TOOL_NAME_MAP] = names

    async def dispatch(priority):
        return await agent.process_llm_result_tools(LLMResult.from_response({"output": [{
            "type": "function_call", "name": "notify_user", "call_id": "call-1",
            "arguments": json.dumps({"message": "hello", "priority": priority}),
        }]}))

    for priority, expected in (("normal", NotificationPriority.NORMAL), ("high", NotificationPriority.HIGH)):
        assert validator.is_valid({"message": "hello", "priority": priority})
        await dispatch(priority)
        assert calls[-1]["priority"] is expected
        assert calls[-1]["display_time"] == 30
    assert not validator.is_valid({"message": "hello", "priority": "urgent"})
    await dispatch("urgent")
    assert len(calls) == 2

    policy["blocked"] = ["plugin:_notify_user:notify_user"]
    blocked_tools, _ = responses_tools.build_responses_function_tools(agent)
    assert "notify_user" not in {tool["name"] for tool in blocked_tools}
    assert await dispatch("normal") is None
    assert len(calls) == 2
    from helpers.llm_result import result_from_metadata
    outputs = [
        item for message in agent.history.all_messages()
        if (result := result_from_metadata(message.metadata))
        for item in result.input_items
        if item["type"] == "function_call_output"
    ]
    assert outputs[-1]["call_id"] == "call-1"
    assert 'Tool "notify_user" is blocked' in outputs[-1]["output"]
    assert "Traceback" not in outputs[-1]["output"]


def test_responses_function_tools_add_empty_properties_to_mcp_schemas(
    monkeypatch,
    tmp_path,
):
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()

    monkeypatch.setattr(
        responses_tools.subagents,
        "get_paths",
        lambda *args, **kwargs: [str(prompt_root)],
    )
    monkeypatch.setattr(
        responses_tools,
        "_mcp_tools",
        lambda agent: [
            (
                "remote_noop",
                {
                    "description": "Remote noop",
                    "input_schema": {"type": "object"},
                },
            )
        ],
    )

    tools, _name_map = responses_tools.build_responses_function_tools(
        FakeAgent(prompt_root)
    )

    assert tools == [
        {
            "type": "function",
            "name": "remote_noop",
            "strict": False,
            "description": "Remote noop",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            },
        }
    ]


def test_response_tool_native_contract_stays_provider_neutral(monkeypatch):
    prompt_root = PROJECT_ROOT / "agents" / "agent0" / "prompts"
    prompt = (prompt_root / "agent.system.tool.response.md").read_text(encoding="utf-8")

    description = tool_policy.tool_prompt_description(
        prompt,
        "response",
        fallback="response",
    )
    monkeypatch.setattr(
        responses_tools.subagents,
        "get_paths",
        lambda *args, **kwargs: [str(prompt_root)],
    )
    monkeypatch.setattr(
        responses_tools,
        "_include_local_tool_prompt",
        lambda agent, tool_name: True,
    )
    monkeypatch.setattr(responses_tools, "_vision_tool_prompt", lambda agent: "")
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda agent: [])
    tools, _name_map = responses_tools.build_responses_function_tools(
        FakeAgent(prompt_root)
    )
    response_tool = next(tool for tool in tools if tool["name"] == "response")

    assert description == "final answer to user"
    assert response_tool["parameters"] == responses_tools._schema_from_prompt(prompt)
    assert response_tool["strict"] is False


def test_complex_prompt_args_are_not_guessed_as_string_schemas():
    path = PROJECT_ROOT / "prompts" / "agent.system.tool.parallel.md"
    schema = responses_tools._schema_from_prompt(path.read_text(encoding="utf-8"))

    assert schema == {
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    }


def test_remote_execution_schemas_match_local_runtime_and_input_contracts():
    params = responses_tools.BUNDLED_TOOL_PARAMETERS
    execution = params["plugins/_code_execution/tools/code_execution_tool.py"]
    keyboard = params["plugins/_code_execution/tools/input.py"]
    assert execution["destination"] == keyboard["destination"] == {"type": "string"}
    assert "input" not in execution["runtime"]["enum"]
    assert "allow_running" not in execution
    assert not set(params).intersection({
        "plugins/_a0_connector/tools/code_execution_remote.py",
        "plugins/_a0_connector/tools/input_remote.py",
    })


def test_bundled_schema_follows_implementation_and_explicit_overrides(monkeypatch, tmp_path):
    tool_path = PROJECT_ROOT / "plugins/_code_execution/tools/code_execution_tool.py"
    custom_path = tmp_path / "code_execution_tool.py"
    monkeypatch.setattr(
        responses_tools.subagents, "get_paths",
        lambda *args: [str(custom_path), str(tool_path)],
    )
    schema = responses_tools._schema_for_tool(None, "code_execution_tool", "")
    assert schema["properties"]["session"] == {"type": "integer"}
    assert schema["properties"]["reset"] == {"type": "boolean"}
    assert "output" in schema["properties"]["runtime"]["enum"]
    assert "code" not in schema.get("required", [])  # Output polling needs no code.
    schema["properties"]["runtime"]["enum"].clear()
    assert responses_tools._schema_for_tool(None, "code_execution_tool", "")["properties"]["runtime"]["enum"]

    custom_path.write_text("class CustomTool: pass\n")
    assert responses_tools._schema_for_tool(None, "code_execution_tool", "") == responses_tools._permissive_schema()
    explicit = 'Input schema for tool_args: {"type":"object","properties":{"custom":{"type":"boolean"}},"required":["custom"],"additionalProperties":false}'
    assert responses_tools._schema_for_tool(None, "code_execution_tool", explicit) == {
        "type": "object", "properties": {"custom": {"type": "boolean"}},
        "required": ["custom"], "additionalProperties": False,
    }


def test_responses_function_tools_include_vision_prompt(monkeypatch, tmp_path):
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()
    _write_prompt(
        prompt_root,
        "agent.system.tools_vision.md",
        """
        ## multimodal vision tools
        ### vision_load
        load images into the model for visual reasoning
        args: `paths` list of absolute image paths
        """,
    )
    agent = FakeAgent(prompt_root)

    monkeypatch.setattr(responses_tools.subagents, "get_paths", lambda *args: [])
    monkeypatch.setattr(
        responses_tools,
        "_vision_tool_prompt",
        lambda _agent: agent.read_prompt("agent.system.tools_vision.md"),
    )
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda _agent: [])

    tools, name_map = responses_tools.build_responses_function_tools(agent)

    assert [tool["name"] for tool in tools] == ["vision_load"]
    assert "load images into the model for visual reasoning" in tools[0]["description"]
    assert "args: `paths` list of absolute image paths" in tools[0]["description"]
    assert tools[0]["parameters"]["properties"] == {}
    assert name_map == {"vision_load": "vision_load"}


def test_local_tool_prompts_use_registered_render_kwargs(monkeypatch, tmp_path):
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()
    basename = "agent.system.tool.text_editor.md"
    _write_prompt(
        prompt_root,
        basename,
        """
        ### text_editor
        read {{default_line_count}} lines by default
        """,
    )
    agent = FakeAgent(
        prompt_root,
        data={
            responses_tools.TOOL_PROMPT_KWARGS_KEY: {
                basename: {"default_line_count": 200}
            }
        },
    )

    monkeypatch.setattr(
        responses_tools.subagents,
        "get_paths",
        lambda *args, **kwargs: [str(prompt_root)],
    )
    monkeypatch.setattr(responses_tools, "_vision_tool_prompt", lambda _agent: "")
    monkeypatch.setattr(
        responses_tools,
        "_include_local_tool_prompt",
        lambda _agent, _tool_name: True,
    )

    prompts = dict(responses_tools._local_tool_prompts(agent))

    assert "{{default_line_count}}" not in prompts["text_editor"]
    assert "read 200 lines by default" in prompts["text_editor"]


def test_explicit_tool_name_precedes_a_generic_heading():
    prompt = """## call sub
subordinate delegation
{"tool_name": "call_subordinate", "tool_args": {}}
"""

    assert responses_tools._tool_names_from_prompt(
        prompt, fallback="call_sub"
    ) == ["call_subordinate"]


def test_bundled_memory_prompt_exposes_the_unified_memory_tool():
    prompt = (
        PROJECT_ROOT / "plugins/_memory/prompts/agent.system.tool.memory.md"
    ).read_text(encoding="utf-8")

    assert responses_tools._tool_names_from_prompt(prompt, fallback="memory") == ["memory"]


def test_native_description_preserves_guidance_and_projects_only_tool_examples():
    prompt = '''### example
Keep every operational rule.
~~~json
{"thoughts":["think"],"headline":"execute","tool_name":"example","tool_args":{"text":"héllo","nested":{"value":true}},}
~~~
{"tool_name":"other","tool_args":{"query":"lookup"}}
```python
payload = {"tool_name":"example","tool_args":{"text":"literal code"}}
```
```json
{"ordinary":"data"}
```
'''
    description = responses_tools._native_tool_description(prompt, 'example')
    assert 'Keep every operational rule.' in description
    assert 'Arguments example:\n```json\n{"text": "héllo", "nested": {"value": true}}' in description
    assert 'Call other with arguments:' in description
    assert '"thoughts"' not in description and '"headline"' not in description
    assert 'payload = {"tool_name":"example","tool_args":{"text":"literal code"}}' in description
    assert '```json\n{"ordinary":"data"}\n```' in description
    assert responses_tools._native_tool_description('rule\n' * 300, 'example').endswith('rule')
    assert len(responses_tools._native_tool_description('rule\n' * 300, 'example')) > 1024


def test_native_system_projection_is_scoped_and_does_not_mutate_inputs():
    from copy import deepcopy
    from helpers import files, litellm_transport

    legacy = 'Legacy format\n~~~json\n{"tool_name":"example"}\n~~~'
    rendered = files.remove_code_fences(legacy, language='json')
    items = [
        {'role':'system','content':f'Custom role\n{rendered}\nTOOLS\nCustom rule'},
        {'role':'developer','content':[{'type':'input_text','text':rendered}]},
        {'role':'user','content':[{'type':'input_text','text':rendered}, {'type':'input_image','image_url':'image-ref'}]},
        {'role':'assistant','content':'Summary stays visible'},
    ]
    original = deepcopy(items)
    kwargs = {
        'responses_state':'local', 'responses_local_input_items':items,
        'responses_prompt_replacements':{legacy:'Native format','TOOLS':'','   ':'Never insert this'},
        'a0_responses_function_tools':[{'type':'function','name':'example','parameters':{'type':'object'}}],
    }
    for build in (
        lambda: litellm_transport.ResponsesTransport.from_chat([], kwargs),
        lambda: litellm_transport.ResponsesTransport.from_input(items, kwargs),
    ):
        request = build()
        assert request['input'][0]['content'] == 'Custom role\nNative format\n\nCustom rule'
        assert request['input'][1]['content'][0]['text'] == 'Native format'
        assert request['input'][2:] == original[2:]
        assert 'responses_prompt_replacements' not in request
        assert items == original
    kwargs['a0_responses_function_tools'] = []
    assert litellm_transport.ResponsesTransport.from_chat([], kwargs)['input'] == original


def test_parallel_native_schema_describes_dependencies_and_background():
    from jsonschema import Draft7Validator

    props = responses_tools.BUNDLED_TOOL_PARAMETERS["tools/parallel.py"]
    call = props["tool_calls"]["items"]
    validator = Draft7Validator(call)
    assert validator.is_valid({"tool_name": "example", "tool_args": {}, "id": "first"})
    assert validator.is_valid({"tool_name": "example", "tool_args": {}, "depends_on": ["first", 0]})
    assert validator.is_valid({"tool_name": "example", "tool_args": {}, "depends_on": "first"})
    assert "never nest parallel" in props["tool_calls"]["description"].lower()
    assert "false" in props["wait"]["description"]
    assert "await waits" in responses_tools.BUNDLED_TOOL_PARAMETERS["tools/task.py"]["action"]["description"]


def test_native_schemas_expose_background_and_coordination_arguments():
    """Native turns project prose docs out, so every promised arg must be in the schema."""
    from helpers import responses_tools

    claimed = {
        "code_execution_tool": {"runtime", "code", "session", "reset", "wait"},
        "call_subordinate": {
            "message", "profile", "name", "reset", "context_id", "attachments", "wait",
        },
        "task": {
            "action", "tool_name", "tool_args", "task_id", "task_ids", "timeout", "tail",
        },
        "parallel": {"tool_calls", "job_ids", "wait", "action", "timeout"},
    }
    for rel_path, params in responses_tools.BUNDLED_TOOL_PARAMETERS.items():
        pass  # mapping exists for the tools below
    bundled = responses_tools.BUNDLED_TOOL_PARAMETERS
    for tool_file, expected in (
        ("plugins/_code_execution/tools/code_execution_tool.py", claimed["code_execution_tool"]),
        ("tools/call_subordinate.py", claimed["call_subordinate"]),
        ("tools/task.py", claimed["task"]),
        ("tools/parallel.py", claimed["parallel"]),
    ):
        declared = set(bundled[tool_file])
        missing = expected - declared
        assert not missing, f"{tool_file} missing native schema keys: {sorted(missing)}"


def _prompt_agent(tmp_path, data=None):
    (tmp_path / "agent.system.tool.alpha.md").write_text(
        "## tool: alpha\n\n```json\n"
        '{"type":"object","properties":{"x":{"type":"string"},"y":{"type":"number"}}}\n'
        "```\n",
        encoding="utf-8",
    )
    (tmp_path / "agent.system.tool.beta.md").write_text(
        "## tool: beta\n\n```json\n"
        '{"type":"object","properties":{"q":{"type":"string"}}}\n'
        "```\n",
        encoding="utf-8",
    )
    agent = FakeAgent(tmp_path, data=data)
    agent._turn_started = 1234.0
    # `_local_tool_prompts` reads through `get_data`; give the fake the real pair.
    agent.set_data = lambda key, value, recursive=True: agent.data.__setitem__(key, value)
    agent.get_data = lambda key, recursive=True: agent.data.get(key)
    return agent


def test_local_tool_prompts_reuse_the_system_prompt_reads(monkeypatch, tmp_path):
    """The tool docs must not be enumerated and read twice per turn.

    `_11_tools_prompt.build_prompt` reads all 71 docs into the system prompt;
    `_local_tool_prompts` then repeated the enumeration and one `read_prompt`
    per file, and `read_prompt` re-resolves `subagents.get_paths` each call.
    Measured 80 ms + 67 ms of path resolution in a 335 ms build.
    """
    agent = _prompt_agent(tmp_path)
    monkeypatch.setattr(responses_tools, "_local_tool_prompts", responses_tools._local_tool_prompts)

    reads = {"n": 0}
    real = agent.read_prompt

    def counted(name, **kw):
        reads["n"] += 1
        return real(name, **kw)

    agent.read_prompt = counted

    # First pass: no published text, so it reads (and caches) normally.
    first = responses_tools._local_tool_prompts(agent)
    assert reads["n"] > 0
    baseline = reads["n"]

    # Publish exactly what `build_prompt` publishes: every doc it read.
    from helpers import files as _files, subagents as _subagents

    dirs = _subagents.get_paths(agent, "prompts")
    tool_files = _files.get_unique_filenames_in_dirs(
        dirs, f"{responses_tools.TOOL_PROMPT_PREFIX}*{responses_tools.TOOL_PROMPT_SUFFIX}"
    )
    published = {}
    for path in tool_files:
        name = path.rsplit("/", 1)[-1]
        try:
            published[name] = real(name)
        except Exception:
            published[name] = _files.read_file(path)
    agent.set_data(
        responses_tools.TOOL_PROMPT_TEXT_KEY,
        {"token": agent._turn_started, "texts": published},
    )

    second = responses_tools._local_tool_prompts(agent)

    # +1 is `_vision_tool_prompt`, a separate single read unrelated to the loop.
    assert reads["n"] <= baseline + 1, "published text must not be re-read"
    # Same tool set as the uncached pass: reuse must not change the output.
    assert [name for name, _ in second] == [name for name, _ in first]


def test_published_tool_text_is_ignored_from_a_previous_turn(monkeypatch, tmp_path):
    # `agent.data` outlives a turn; an untagged cache would serve stale docs.
    agent = _prompt_agent(tmp_path)
    agent.set_data(
        responses_tools.TOOL_PROMPT_TEXT_KEY,
        {"token": -1.0, "texts": {"agent.system.tool.alpha.md": "## tool: stale\n"}},
    )

    result = responses_tools._local_tool_prompts(agent)

    # The stale text names a tool called "stale"; a fresh read of the real file
    # must not produce it.
    assert "stale" not in [name for name, _ in result]
    assert result, "the real prompt files must still be read"


def test_system_prompt_cache_hit_keeps_responses_prompt_replacements(monkeypatch, tmp_path):
    """A warm system-prompt cache must not empty `responses_prompt_replacements`.

    `responses_history.start_prompt()` POPS that key every iteration, and the
    inner loop clears `params_temporary` entirely. The key is repopulated only by
    the three `system_prompt` extensions (`register_prompt`). A
    `_system_prompt_cache` hit skips `get_system_prompt`, so the extensions never
    run and the dict stays empty: the tools prompt stops being blanked and the
    native/MCP protocol replacements vanish.

    Drives the REAL `Agent.prepare_prompt` twice, so it fails if the restore
    branch in `prepare_prompt` is removed.
    """
    import asyncio

    from agent import Agent, AgentConfig, LoopData

    # Do NOT build a real AgentContext: its `agent_init` hooks
    # (`_15_load_profile_settings` -> `plugins.get_enabled_plugin_paths` ->
    # `get_plugins_list`) mkdir and cache against the REAL `<repo>/usr/plugins`.
    # That pollutes a process-global cache keyed on the live tree and made an
    # unrelated suite fail with FileExistsError on its own tmp `usr/plugins`.
    # A bare Agent is all `prepare_prompt` needs.
    config = AgentConfig(mcp_servers="")
    agent = Agent.__new__(Agent)
    agent.config = config
    from unittest.mock import MagicMock

    agent.context = SimpleNamespace(
        id="test-cache-replacements",
        log=MagicMock(),
        get_data=lambda key, default=None: default,
        data={},
    )
    agent.data = {}
    agent.set_data = lambda key, value: agent.data.__setitem__(key, value)
    agent.get_data = lambda key, default=None: agent.data.get(key, default)
    agent.loop_data = LoopData()
    agent._system_prompt_cache = None
    agent._system_prompt_replacements_cache = None
    agent._prompt_fingerprint_turn = ""
    agent._system_prompt_fingerprint = ""
    agent.history = SimpleNamespace(output=lambda: [])
    # `prepare_prompt` dispatches real extension hooks around the cache. Stub the
    # dispatch: this test is about the cache/restore contract, not the hooks.
    async def _no_extensions(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "helpers.extension.call_extensions_async", _no_extensions
    )

    # One `register_prompt` equivalent: the extensions run inside get_system_prompt.
    calls = {"n": 0}

    async def fake_get_system_prompt(loop_data=None):
        calls["n"] += 1
        loop_data.params_temporary["responses_prompt_replacements"] = {"TOOL DOCS": ""}
        return ["SYSTEM"]

    agent.get_system_prompt = fake_get_system_prompt

    async def run_twice():
        loop_data = LoopData()
        agent.loop_data = loop_data
        # Iteration 1: cache cold, extensions run, replacements populated.
        await agent.prepare_prompt(loop_data=loop_data)
        first = dict(loop_data.params_temporary.get("responses_prompt_replacements") or {})
        assert first, "iteration 1 must populate replacements"
        # The specific contract whose loss ships duplicated tool docs on every
        # iteration 2+: the `tools` section registers the tool prompt -> "" so the
        # text docs are blanked for the native schemas. Asserting only "non-empty"
        # would still pass if a future refactor stopped registering `tools`.
        assert any(value == "" for value in first.values()), (
            f"the tools section must register its prompt -> ''; got {first!r}"
        )

        # Iteration 2: the inner loop clears params_temporary; the prompt cache is warm.
        loop_data.params_temporary = {}
        await agent.prepare_prompt(loop_data=loop_data)
        second = dict(loop_data.params_temporary.get("responses_prompt_replacements") or {})
        return first, second, calls["n"]

    first, second, n = asyncio.run(run_twice())

    assert n == 1, "the warm cache must not re-run get_system_prompt"
    assert second == first, (
        "a cache hit must restore responses_prompt_replacements; "
        f"got {second!r} on iteration 2"
    )


def test_prose_heading_does_not_name_a_tool_that_cannot_be_dispatched(
    monkeypatch, tmp_path
):
    """A markdown section title must not become the advertised tool name.

    `todo_list` ships docs whose first heading is prose ("## Creating Tasks")
    while the module is `todo_create_task.py`. Heading-derived naming published
    `Creating`, which resolves to the Unknown tool: advertised, uncallable, and
    paid for on every call. The basename is the name the dispatcher resolves, so
    it must win whenever the heading name has no tool module.
    """
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()
    (tmp_path / "tools").mkdir()
    # Implementation exists only under the basename.
    (tmp_path / "tools" / "todo_create_task.py").write_text("", encoding="utf-8")
    _write_prompt(
        prompt_root,
        "agent.system.tool.todo_create_task.md",
        "## Creating Tasks\n\nCreate a task in the shared list.",
    )
    # A heading that DOES match its module keeps the heading name (e.g. code_exe).
    _write_prompt(
        prompt_root,
        "agent.system.tool.code_exe.md",
        "### code_execution_tool\nrun terminal commands",
    )
    (tmp_path / "tools" / "code_execution_tool.py").write_text("", encoding="utf-8")

    def fake_paths(agent, kind, filename=None):
        if kind == "tools":
            return [] if filename else [str(tmp_path / "tools")]
        return [str(prompt_root)]

    monkeypatch.setattr(responses_tools.subagents, "get_paths", fake_paths)
    monkeypatch.setattr(
        responses_tools, "_include_local_tool_prompt", lambda a, t: True
    )
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda agent: [])
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: {"mode": "all"})
    monkeypatch.setattr(
        tool_policy,
        "resolve_tool",
        lambda agent, name, **kwargs: SimpleNamespace(allowed=True),
    )

    tools, name_map = responses_tools.build_responses_function_tools(
        FakeAgent(prompt_root)
    )
    names = {tool["name"] for tool in tools}

    assert "todo_create_task" in names, f"basename must be advertised; got {names}"
    assert "Creating" not in names, "a prose heading must not name a tool"
    assert "code_execution_tool" in names and "code_exe" not in names


def test_action_dispatch_doc_exposes_an_enum_and_every_value_dispatches(
    monkeypatch, tmp_path
):
    """A doc that dispatches on `tool:action` must advertise that argument.

    `todo_tool`'s schema was empty while its doc said `todo_tool:<action>`, so the
    model never learned `action` existed and every native call arrived action-less
    (refused by the implementation). The enum is derived from the doc's own
    declarations: JSON examples for most actions, headings for those with no
    example (`unlink_chat`).
    """
    prompt_root = tmp_path / "prompts"
    prompt_root.mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "todo_tool.py").write_text("", encoding="utf-8")
    # Headings must start at column 0; `TOOL_HEADING_PATTERN` allows <=3 spaces,
    # and `_write_prompt` only strips the outer block, so an indented fixture
    # would silently produce no headings at all.
    (prompt_root / "agent.system.tool.todo_tool.md").write_text(
        "# Todo Tool\n"
        "Call as `todo_tool:<action>`.\n"
        "### `todo_tool:create` - Create\n"
        '{"tool_name": "todo_tool:create", "tool_args": {"title": "x"}}\n'
        "### `todo_tool:stats` - Stats\n"
        '{"tool_name": "todo_tool:stats", "tool_args": {}}\n'
        "### `todo_tool:unlink_chat` - Unlink (no JSON example)\n",
        encoding="utf-8",
    )

    def fake_paths(agent, kind, filename=None):
        if kind == "tools":
            return [] if filename else [str(tmp_path / "tools")]
        return [str(prompt_root)]

    monkeypatch.setattr(responses_tools.subagents, "get_paths", fake_paths)
    monkeypatch.setattr(responses_tools, "_include_local_tool_prompt", lambda a, t: True)
    monkeypatch.setattr(responses_tools, "_mcp_tools", lambda agent: [])
    monkeypatch.setattr(tool_policy, "get_policy", lambda agent: {"mode": "all"})
    monkeypatch.setattr(
        tool_policy,
        "resolve_tool",
        lambda agent, name, **kwargs: SimpleNamespace(allowed=True),
    )

    tools, _ = responses_tools.build_responses_function_tools(FakeAgent(prompt_root))
    entry = next(t for t in tools if t["name"] == "todo_tool")
    props = entry["parameters"]["properties"]

    assert "action" in props, "the dispatcher argument must be declared"
    assert props["action"]["enum"] == ["create", "stats", "unlink_chat"]
    assert entry["parameters"].get("required") == ["action"]


def test_action_enum_is_not_invented_for_docs_that_do_not_dispatch():
    """Guard against turning an ordinary doc into a fake action tool."""
    assert (
        responses_tools._action_schema_from_prompt(
            "code_execution_tool", "### code_execution_tool\nrun terminal commands"
        )
        is None
    )
    # A different tool's compound example must not leak into this tool's enum.
    assert (
        responses_tools._action_schema_from_prompt(
            "todo_tool", '{"tool_name": "other_tool:create"}'
        )
        is None
    )


def test_native_tool_description_reparses_a_doc_only_once(monkeypatch):
    """A repeated (tool_name, doc) must not re-run the JSON parser.

    The description build re-parses every fenced JSON example in the tool doc:
    measured 173 ms per turn across 68 docs, and the schema build reruns each
    turn. The cache only pays off if the uncached path is actually skipped, so
    that call count is the contract -- output equality alone is guaranteed by
    the code being pure and would pass with the cache disabled.
    """
    prompt = (
        "### example\n"
        '{"tool_name": "example", "tool_args": {"a": 1}}\n'
        "```json\n"
        '{"tool_name": "other_tool", "tool_args": {"b": 2}}\n'
        "```\n"
    )
    responses_tools._NATIVE_DESC_CACHE.clear()
    calls = []
    real = responses_tools._native_tool_description_uncached

    def counting(p, n):
        calls.append((n, p))
        return real(p, n)

    monkeypatch.setattr(responses_tools, "_native_tool_description_uncached", counting)

    first = responses_tools._native_tool_description(prompt, "example")
    second = responses_tools._native_tool_description(prompt, "example")
    assert first == second
    assert len(calls) == 1, f"reparsed {len(calls)} times; cache did not hit"

    # A different tool_name is a distinct key and must parse.
    responses_tools._native_tool_description(prompt, "other_tool")
    assert len(calls) == 2

    # A changed doc must not serve the old rendering.
    edited = prompt.replace('"a": 1', '"a": 99')
    assert '"a": 99' in responses_tools._native_tool_description(edited, "example")
    assert len(calls) == 3


def test_native_tool_description_cache_stays_bounded():
    responses_tools._NATIVE_DESC_CACHE.clear()
    for i in range(responses_tools._NATIVE_DESC_CACHE_LIMIT + 10):
        responses_tools._native_tool_description(f"doc {i}", f"tool_{i}")
    assert len(responses_tools._NATIVE_DESC_CACHE) <= responses_tools._NATIVE_DESC_CACHE_LIMIT


@pytest.mark.asyncio
async def test_native_admission_masks_rejection_allows_sibling_and_skips_all_denied(monkeypatch):
    """Real admission boundary: one rejected call must be masked and side-effect-free,
    an admitted sibling must execute exactly once, and an all-denied schedule must
    never run any tool body."""
    import json
    from types import SimpleNamespace

    from agent import Agent, AgentConfig, AgentContextType, LoopData
    from helpers import extension, history
    from helpers.errors import RepairableException
    from helpers.llm_result import LLMResult, result_from_metadata
    from helpers.log import Log
    from helpers.tool import Response

    secret = "sk-zzzz-admission-fixture-not-a-key-9999"
    monkeypatch.setenv("A0_PARALLEL_TOOLS", "1")

    agent = object.__new__(Agent)
    ctx_data = {}
    agent.context = SimpleNamespace(
        id="admission-fixture", paused=False, type=AgentContextType.USER, log=Log(),
        data=ctx_data, get_data=lambda key, *a: ctx_data.get(key),
        set_data=lambda key, value: ctx_data.update({key: value}),
    )
    agent.config = AgentConfig(profile="default", mcp_servers="")
    agent.data = {}
    agent.loop_data = LoopData()
    agent.history = history.History(agent)
    agent._turn_started = 1
    agent.intervention = None
    agent.number = 0
    agent.agent_name = "A0"
    effects = []

    class DummyTool:
        concurrency_safe = True
        def __init__(self, name):
            self.name = name
        async def before_execution(self, **kwargs):
            return None
        async def after_execution(self, response, **kwargs):
            return None
        async def execute(self, **kwargs):
            effects.append(self.name)
            return Response(message="allowed effect ran", break_loop=False)

    agent._resolve_tool_for_call = lambda tool_name, tool_args, message: DummyTool(tool_name)

    original = extension.call_extensions_async

    async def reject(point, *args, **kwargs):
        if point == "tool_execute_before" and kwargs.get("tool_name") in {"blocked_a", "blocked_b"}:
            raise RepairableException(f"admission denied: {secret}")
        return await original(point, *args, **kwargs)

    monkeypatch.setattr(extension, "call_extensions_async", reject)
    agent.data[Agent.DATA_NAME_RESPONSES_TOOL_NAME_MAP] = {}

    def llm(calls):
        return LLMResult.from_response({"output": [
            {"type": "function_call", "name": name, "call_id": f"call_{index}",
             "arguments": json.dumps(args)}
            for index, (name, args) in enumerate(calls)
        ]})

    result = llm([("blocked_a", {"value": "forbidden"}), ("echo_fixture", {"value": "allowed"})])
    assert await agent.process_llm_result_tools(result) is None
    assert effects == ["echo_fixture"]

    outbound = []
    for message in agent.history.all_messages():
        if result_from_metadata(message.metadata):
            outbound.extend(agent._responses_input_items_for_message(None, message))
    persisted = json.dumps([m.to_dict() for m in agent.history.all_messages()])
    outbound_text = json.dumps(outbound)
    assert secret not in persisted and secret not in outbound_text
    assert "§§secret(" in json.loads(outbound_text)[0]["output"]
    assert sum(1 for item in outbound if item.get("call_id") == "call_0") == 1

    effects.clear()
    agent._repairable_tool_errors = 0
    denied = llm([("blocked_a", {"value": "x"}), ("blocked_b", {"value": "y"})])
    assert await agent.process_llm_result_tools(denied) is None
    assert effects == []
