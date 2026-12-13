# Message admission

`reserve_message` shares retry detection across WebUI, local socket, direct API, and connector sends. Reservations use the resolved chat instance and log generation. Duplicate callers return their existing duplicate acknowledgement without running upload, extension, logging, or dispatch work. Only active reservations occupy the shared table; all exits release them.

`MessageAdmission.dispatch` preserves the pre-dispatch UI row order. Failures before admission mark the row not sent so its ID remains retryable; a later plugin error cannot erase a turn the agent already accepted. Request fingerprints live only in memory, never in chat serialization. Legacy/restored user rows are compared by visible text and attachment names.

Verify with `pytest tests/test_message_idempotency.py tests/test_a0_connector_attachment_metadata.py tests/test_socket_handlers.py` using isolated chat and upload state.
