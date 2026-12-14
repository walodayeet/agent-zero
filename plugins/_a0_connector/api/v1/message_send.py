"""POST /api/plugins/_a0_connector/v1/message_send."""
from __future__ import annotations

import base64
import os
import uuid

from helpers.api import Request, Response
from helpers.message_admission import AttachmentConflict, DuplicateMessage, attachment_conflict_response, encoded_attachment_identity, reserve_message
from helpers.print_style import PrintStyle
from helpers.security import safe_filename
import plugins._a0_connector.api.v1.base as connector_base


class MessageSend(connector_base.ProtectedConnectorApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        from agent import UserMessage
        from helpers import files
        from plugins._a0_connector.helpers.chat_context import (
            ConnectorContextError,
            create_context,
            get_existing_context,
        )

        message = str(input.get("message", "")).strip()
        if not message:
            return Response(
                response='{"error": "message is required"}',
                status=400,
                mimetype="application/json",
            )

        context_id = (
            str(
                input.get("context_id", input.get("context", input.get("ctxid", "")))
            ).strip()
            or None
        )
        current_context_id = (
            str(input.get("current_context", input.get("current_context_id", ""))).strip()
            or None
        )
        project_name = str(input.get("project_name", "")).strip() or None
        agent_profile = str(input.get("agent_profile", "")).strip() or None
        attachments_data = input.get("attachments", [])

        uploads = []
        if isinstance(attachments_data, list):
            for attachment in attachments_data:
                if not isinstance(attachment, dict):
                    continue
                filename = safe_filename(str(attachment.get("filename", "")).strip())
                encoded = str(attachment.get("base64", "")).strip()
                if filename and encoded:
                    uploads.append((filename, encoded))

        try:
            if context_id:
                context = get_existing_context(
                    context_id,
                    agent_profile=agent_profile,
                    project_name=project_name,
                )
            else:
                context = create_context(
                    lock=self.thread_lock,
                    current_context_id=current_context_id,
                    agent_profile=agent_profile,
                    project_name=project_name,
                )
                context_id = context.id
        except ConnectorContextError as exc:
            return Response(
                response=f'{{"error": "{str(exc)}"}}',
                status=exc.status_code,
                mimetype="application/json",
            )
        except Exception as exc:
            return Response(
                response=f'{{"error": "Failed to activate project: {str(exc)}"}}',
                status=400,
                mimetype="application/json",
            )

        incoming_id = input.get("client_message_id") or input.get("message_id")
        try:
            content_digest = stable_digest = None
            if incoming_id:
                content_digest, stable_digest = encoded_attachment_identity(uploads)
            async with reserve_message(
                context, incoming_id, message, (name for name, _ in uploads),
                content_digest=content_digest, stable_digest=stable_digest,
            ) as admission:
                if isinstance(admission, DuplicateMessage):
                    return {
                        "context_id": context_id,
                        "status": "completed",
                        "response": "Duplicate message ignored.",
                        "attachment_verification_unavailable": True,
                    }
                if admission is None:
                    return {
                        "context_id": context_id,
                        "status": "completed",
                        "response": "Duplicate message ignored.",
                    }

                attachment_paths = []
                if uploads:
                    upload_folder = files.get_abs_path("usr/uploads")
                    os.makedirs(upload_folder, exist_ok=True)
                    for filename, encoded in uploads:
                        try:
                            with open(os.path.join(upload_folder, filename), "wb") as handle:
                                handle.write(base64.b64decode(encoded))
                            attachment_paths.append(os.path.join("/a0/usr/uploads", filename))
                        except Exception as exc:
                            PrintStyle.error(f"[a0-connector] attachment error: {exc}")

                from helpers import task_runtime
                task_runtime.resume_wakes(context)
                message_id = str(incoming_id) if incoming_id else str(uuid.uuid4())
                row = context.log.log(
                    type="user",
                    heading="",
                    content=message,
                    kvps={"attachments": [os.path.basename(path) for path in attachment_paths]},
                    id=message_id,
                    expected_guid=admission.guid, admission_pending=True,
                )
                task = admission.dispatch(
                    UserMessage(message=message, attachments=attachment_paths, id=message_id),
                    row,
                    context.communicate_human,
                )
            result = await task.result()
            return {
                "context_id": context_id,
                "status": "completed",
                "response": result,
            }
        except AttachmentConflict:
            return attachment_conflict_response()
        except Exception as exc:
            PrintStyle.error(f"[a0-connector] message_send error: {exc}")
            return Response(
                response=f'{{"error": "{str(exc)}"}}',
                status=500,
                mimetype="application/json",
            )
