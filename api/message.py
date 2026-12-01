from agent import AgentContext, UserMessage
from helpers.api import ApiHandler, Request, Response

from helpers import files, extension, message_queue as mq
import os
from helpers.security import safe_filename
from helpers.defer import DeferredTask


class EmptyMessage(Exception):
    """Empty user text with no attachments: reject instead of running a turn."""


class Message(ApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        try:
            task, context = await self.communicate(input=input, request=request)
        except EmptyMessage:
            return Response("Empty message", status=400)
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

    async def communicate(self, input: dict, request: Request):
        # Handle both JSON and multipart/form-data
        if request.content_type.startswith("multipart/form-data"):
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
            input_data = request.get_json()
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
                existing = any(
                    str(getattr(item, "id", "")) == str(message_id)
                    for item in context.log.logs
                )
            except Exception:
                existing = False
            if existing:
                return None, context

        # call extension point, alow it to modify data
        data = { "message": message, "attachment_paths": attachment_paths }
        await extension.call_extensions_async("user_message_ui", agent=context.get_agent(), data=data)
        message = data.get("message", "")
        attachment_paths = data.get("attachment_paths", [])
        if data.get("model_not_configured"):
            return None, context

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
