## available tools
use ONLY the tools listed below. match names exactly. do NOT invent tool names.
Action names are not tool names. Do not invent top-level `multi` or generic batch tools. Keep tool-specific actions inside `tool_args`.
Batching rule: when two or more calls are independent (none needs another's result), issue them together in the SAME assistant message — several native function calls, or one batch call for stateful tools that each need their own context. A single call per message is for dependent steps only.
{{tools}}
