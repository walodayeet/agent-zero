from agent import AgentContext, UserMessage
from helpers.api import ApiHandler, Request, Response

from helpers import files, extension, message_queue as mq
import os
from helpers.security import safe_filename
from helpers.defer import DeferredTask
from helpers.message_admission import AttachmentConflict, DuplicateMessage, attachment_conflict_response, attachment_identity, reserve_message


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
        except AttachmentConflict:
            return attachment_conflict_response()
        except ModelNotConfigured:
            # Let the subclass decide; `MessageAsync.respond` returns the gate
            # payload so the WebUI can open the model-setup flow.
            return await self.respond(
                None,
                AgentContext.current() or self.use_context(input.get("context", "")),
            )
        if task is None or isinstance(task, DuplicateMessage):
            # Idempotent retry: this message id is already in the chat.
            payload = {"message": "Duplicate message ignored.", "context": context.id}
            if isinstance(task, DuplicateMessage) and task.attachment_verification_unavailable:
                payload["attachment_verification_unavailable"] = True
            return payload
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
            uploads = []
            for attachment in request.files.getlist("attachments"):
                if attachment.filename and (filename := safe_filename(attachment.filename)):
                    uploads.append((filename, attachment))
        else:
            # Handle JSON request as before
            input_data = input if request is None else request.get_json()
            text = input_data.get("text", "")
            ctxid = input_data.get("context", "")
            message_id = input_data.get("message_id", None)
            uploads = []

        context = self.use_context(ctxid)
        content_digest = stable_digest = None
        if message_id and uploads:
            content_digest, stable_digest = attachment_identity(
                item.stream for _, item in uploads
            )
        async with reserve_message(
            context, message_id, text, (name for name, _ in uploads),
            content_digest=content_digest, stable_digest=stable_digest,
        ) as admission:
            if isinstance(admission, DuplicateMessage):
                return admission, context
            if admission is None:
                return None, context

            attachment_paths = []
            if uploads:
                upload_folder_ext = files.get_abs_path("usr/uploads")
                os.makedirs(upload_folder_ext, exist_ok=True)
                for filename, attachment in uploads:
                    attachment.save(files.get_abs_path(upload_folder_ext, filename))
                    attachment_paths.append(os.path.join("/a0/usr/uploads", filename))

            from helpers import task_runtime, secret_paste
            task_runtime.resume_wakes(context)

            # Stash pasted credentials before hooks, logging, or dispatch.
            message, _stashed = secret_paste.stash_pasted_secrets(text, context.id)
            data = {"message": message, "attachment_paths": attachment_paths}
            await extension.call_extensions_async("user_message_ui", agent=context.get_agent(), data=data)
            message = data.get("message", "")
            attachment_paths = data.get("attachment_paths", [])
            if data.get("model_not_configured"):
                raise ModelNotConfigured()
            if (not isinstance(message, str) or not message.strip()) and not attachment_paths:
                raise EmptyMessage()

            admission.check_current()
            row = mq.log_user_message(context, message, attachment_paths, message_id, expected_guid=admission.guid, admission_pending=True)
            from agent import _loop_timing_mark
            _loop_timing_mark("api_message_received")
            task = admission.dispatch(
                UserMessage(message=message, attachments=attachment_paths, id=message_id or ""),
                row,
                context.communicate_human,
            )
            return task, context
