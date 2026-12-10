from agent import AgentContext, UserMessage
from helpers.api import ApiHandler, Request, Response

from helpers import files, extension, message_queue as mq
import os
from helpers.security import safe_filename
from helpers.defer import DeferredTask


class EmptyMessage(Exception):
    """Empty user text with no attachments: reject instead of running a turn."""


class ModelNotConfigured(Exception):
    """No chat model is usable: let the caller return the setup-gate payload.

    `communicate` used to return `(None, context)` for BOTH this and a
    duplicate-id retry, and `process` translated every `None` into
    "Duplicate message ignored." That made `MessageAsync.respond`'s
    `model_not_configured` branch dead code: the WebUI received "duplicate"
    instead of the gate payload, so `webui/index.js` never opened the setup
    flow and the optimistic row was stranded.
    """


class Message(ApiHandler):
    async def process(self, input: dict, request: Request | None) -> dict | Response:
        try:
            task, context = await self.communicate(input=input, request=request)
        except EmptyMessage:
            return Response("Empty message", status=400)
        except ModelNotConfigured:
            # Let the subclass decide; `MessageAsync.respond` returns the gate
            # payload so the WebUI can open the model-setup flow.
            return await self.respond(
                None,
                AgentContext.current() or self.use_context(input.get("context", "")),
            )
        if task is None:
            # Idempotent retry: this message id is already in the chat.
            return {"message": "Duplicate message ignored.", "context": context.id}
        return await self.respond(task, context)

    async def respond(self, task: DeferredTask, context: AgentContext):
        if task is None:
            return {
                "message": "Model not configured.",
                "model_not_configured": True,
                "context": context.id,
            }
        result = await task.result()  # type: ignore
        return {
            "message": result,
            "context": context.id,
        }

    async def communicate(self, input: dict, request: Request | None):
        # Handle both JSON and multipart/form-data
        if request is not None and (request.content_type or "").startswith("multipart/form-data"):
            text = request.form.get("text", "")
            ctxid = request.form.get("context", "")
            message_id = request.form.get("message_id", None)
            attachments = request.files.getlist("attachments")
            attachment_paths = []

            upload_folder_int = "/a0/usr/uploads"
            upload_folder_ext = files.get_abs_path("usr/uploads") # for development environment

            if attachments:
                os.makedirs(upload_folder_ext, exist_ok=True)
                for attachment in attachments:
                    if attachment.filename is None:
                        continue
                    filename = safe_filename(attachment.filename)
                    if not filename:
                        continue
                    save_path = files.get_abs_path(upload_folder_ext, filename)
                    attachment.save(save_path)
                    attachment_paths.append(os.path.join(upload_folder_int, filename))
        else:
            # Handle JSON request as before
            input_data = input if request is None else request.get_json()
            text = input_data.get("text", "")
            ctxid = input_data.get("context", "")
            message_id = input_data.get("message_id", None)
            attachment_paths = []

        # Now process the message
        message = text

        # Obtain agent context
        context = self.use_context(ctxid)
        from helpers import task_runtime

        task_runtime.resume_wakes(context)

        # A client retry (dropped connection, mobile reconnect) must not create a
        # second row or a second turn for the same message id.
        if message_id:
            try:
                # Only a USER row with the SAME text is a retry. Matching any row
                # type dropped a real message whenever its id happened to collide
                # with a response row or a queue drain's reused temp id, and the
                # user was told "duplicate" with a 200 while their text vanished.
                incoming = (message or "").strip()
                existing = any(
                    str(getattr(item, "id", "")) == str(message_id)
                    and str(getattr(item, "type", "")) == "user"
                    and str(getattr(item, "content", "") or "").strip() == incoming
                    for item in context.log.logs
                )
            except Exception:
                existing = False
            if existing:
                return None, context

        # A pasted credential must never reach chat.json or the turn journal. Move
        # each one into a 0600 file outside every served directory and leave the
        # path in the transcript, so the agent can `cat` it but the log cannot
        # leak the value. Runs before the extension point so extensions see the
        # already-redacted message.
        from helpers import secret_paste

        message, _stashed = secret_paste.stash_pasted_secrets(
            message, getattr(context, "id", "") or ""
        )

        # call extension point, alow it to modify data
        data = { "message": message, "attachment_paths": attachment_paths }
        await extension.call_extensions_async("user_message_ui", agent=context.get_agent(), data=data)
        message = data.get("message", "")
        attachment_paths = data.get("attachment_paths", [])
        if data.get("model_not_configured"):
            raise ModelNotConfigured()

        # An empty text with no attachments used to start a real turn: the model
        # received an empty user message, burned a call, and answered with a
        # greeting while the chat showed a blank user row (a double-send or an
        # empty Enter looked like the app ignored the question).
        if not isinstance(message, str) or not message.strip():
            if not attachment_paths:
                raise EmptyMessage()

        # Store attachments in agent data
        # context.agent0.set_data("attachments", attachment_paths)

        # Log to console and UI using helper function
        mq.log_user_message(context, message, attachment_paths, message_id)

        from agent import _loop_timing_mark
        _loop_timing_mark("api_message_received")
        return context.communicate(UserMessage(message=message, attachments=attachment_paths, id=message_id or "")), context
