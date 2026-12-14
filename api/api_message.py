import base64
import os
import uuid
from datetime import datetime, timezone
from agent import AgentContext, UserMessage, AgentContextType
from helpers.api import ApiHandler, Request, Response
from helpers import files, projects
from helpers.print_style import PrintStyle
from helpers.message_admission import AttachmentConflict, DuplicateMessage, attachment_conflict_response, encoded_attachment_identity, reserve_message
from helpers.projects import activate_project
from helpers.security import safe_filename
from initialize import initialize_agent


class ApiMessage(ApiHandler):
    @classmethod
    def requires_auth(cls) -> bool:
        return False  # No web auth required

    @classmethod
    def requires_csrf(cls) -> bool:
        return False  # No CSRF required

    @classmethod
    def requires_api_key(cls) -> bool:
        return True  # Require API key

    async def process(self, input: dict, request: Request) -> dict | Response:
        # Extract parameters
        context_id = input.get("context_id", "")
        message = input.get("message", "")
        attachments = input.get("attachments") or []
        lifetime_hours = input.get("lifetime_hours", 24)  # Default 24 hours
        project_name = input.get("project_name", None)
        agent_profile = input.get("agent_profile", None)
        try:
            lifetime_hours = float(lifetime_hours)
            if lifetime_hours <= 0:
                raise ValueError("lifetime_hours must be greater than 0")
        except (TypeError, ValueError):
            return Response(
                '{"error": "lifetime_hours must be a positive number"}',
                status=400,
                mimetype="application/json",
            )
        
        # Set an agent if profile provided
        override_settings = {}
        if agent_profile:
            override_settings["agent_profile"] = agent_profile

        if not message:
            return Response('{"error": "Message is required"}', status=400, mimetype="application/json")

        # Get or create context
        if context_id:
            context = AgentContext.use(context_id)
            if not context:
                return Response('{"error": "Context not found"}', status=404, mimetype="application/json")

            # Validation: if agent profile is provided, it must match the exising
            if agent_profile and context.agent0.config.profile != agent_profile:
                return Response('{"error": "Cannot override agent profile on existing context"}', status=400, mimetype="application/json")
            

            # Validation: if project is provided but context already has different project
            existing_project = context.get_data(projects.CONTEXT_DATA_KEY_PROJECT)
            if project_name and existing_project and existing_project != project_name:
                return Response('{"error": "Project can only be set on first message"}', status=400, mimetype="application/json")
        else:
            config = initialize_agent(override_settings=override_settings)
            context = AgentContext(config=config, type=AgentContextType.USER)
            AgentContext.use(context.id)
            context_id = context.id
            # Activate project if provided
            if project_name:
                try:
                    activate_project(context_id, project_name)
                except Exception as e:
                    # Handle project or context errors more gracefully
                    error_msg = str(e)
                    PrintStyle.error(f"Failed to activate project '{project_name}' for context '{context_id}': {error_msg}")
                    return Response(
                        f'{{"error": "Failed to activate project \\"{project_name}\\""}}',
                        status=500,
                        mimetype="application/json",
                    )

        incoming_id = input.get("message_id")
        uploads = [
            (safe_filename(attachment["filename"]), attachment["base64"])
            for attachment in attachments
            if isinstance(attachment, dict) and "filename" in attachment and "base64" in attachment
        ]
        try:
            content_digest = stable_digest = None
            if incoming_id:
                content_digest, stable_digest = encoded_attachment_identity(
                    [(name, encoded) for name, encoded in uploads if name]
                )
            async with reserve_message(
                context, incoming_id, message, (name for name, _ in uploads if name),
                content_digest=content_digest, stable_digest=stable_digest,
            ) as admission:
                if isinstance(admission, DuplicateMessage):
                    return {
                        "context_id": context_id,
                        "response": "Duplicate message ignored.",
                        "attachment_verification_unavailable": True,
                    }
                if admission is None:
                    return {"context_id": context_id, "response": "Duplicate message ignored."}

                from helpers import secret_paste, task_runtime
                task_runtime.resume_wakes(context)
                context.set_data("lifetime_hours", lifetime_hours)
                context.last_message = datetime.now(timezone.utc)
                message, _stashed = secret_paste.stash_pasted_secrets(message, context_id)

                attachment_paths = []
                if uploads:
                    upload_folder = files.get_abs_path("usr/uploads")
                    os.makedirs(upload_folder, exist_ok=True)
                    for filename, encoded in uploads:
                        if not filename:
                            continue
                        try:
                            file_content = base64.b64decode(encoded)
                            with open(os.path.join(upload_folder, filename), "wb") as f:
                                f.write(file_content)
                            attachment_paths.append(os.path.join("/a0/usr/uploads", filename))
                        except Exception as e:
                            PrintStyle.error(f"Failed to process attachment {filename}: {e}")

                from agent import _loop_timing_mark
                from helpers.message_queue import log_user_message
                msg_id = str(incoming_id) if incoming_id else str(uuid.uuid4())
                row = log_user_message(context, message, attachment_paths, msg_id, source=" (external API)", expected_guid=admission.guid, admission_pending=True)
                _loop_timing_mark("api_message_received")
                task = admission.dispatch(
                    UserMessage(message=message, attachments=attachment_paths, id=msg_id),
                    row,
                    context.communicate_human,
                )
            result = await task.result()

            return {
                "context_id": context_id,
                "response": result
            }

        except AttachmentConflict:
            return attachment_conflict_response()
        except Exception as e:
            PrintStyle.error(f"External API error: {e}")
            return Response(f'{{"error": "{str(e)}"}}', status=500, mimetype="application/json")
