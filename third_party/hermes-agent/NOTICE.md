# Hermes Agent

Some NAOTA code is adapted from Hermes Agent by Nous Research (https://github.com/NousResearch/hermes-agent),
used under the MIT License. The full license text is in `LICENSE` next to this file.

Files in NAOTA with code adapted from Hermes Agent (and the Hermes source each one follows):

- `server/tool_args_repair.py`: `agent/message_sanitization.py` (repair of malformed tool-call argument JSON)
- `server/compaction.py` (`_language_rule`): `agent/context_compressor.py` (summary language keyed on the user's own messages)
- `server/secret_redact.py` (`redact_secret_fields`): `agent/redact.py` (credentials masked by field name: KEY=value, JSON/repr fields, numeric credentials)
- `server/safe_redirect.py`: `hermes_cli/urllib_security.py` (a key-bearing urllib request drops its credentials on a cross-origin redirect)
- `server/inbound_media.py`: `gateway/relay/media.py`, `gateway/relay/adapter_inbound_media.py` (an inbound attachment that cannot be downloaded leaves one fixed note for the model, with no URL or error text)
- `server/bot_gateway.py` (`_batch_of_sender`): `gateway/platforms/event.py` (messages queued while the bot is busy are batched per sender, so one turn never carries two senders)
- `server/secret_redact.py` (`_ASSIGN_RE`, `_QUERY_SECRET_RE`): `hermes_cli/debug_redaction.py`, `agent/redact.py` (any-case secret-named key=value with a quoted value running to its own closing quote; credential query parameters)
- `server/ip_safety.py`: `utils/url_safety.py` (`_embedded_ipv4`, `_rfc6052_ipv4`, `_floor_ipv4_readings`: IPv6 addresses that carry an IPv4 are judged by that IPv4)
- `server/engine.py` (`WHOLE_RESULT`, `_clip_name`): `tools/results.py` (a loaded skill reaches the model whole instead of a head+tail cut)
- `server/secret_redact.py` (`_redact_url_userinfo`): `agent/redact.py`, `agent/redact_db_url.py` (`_URL_USERINFO_PAIR_RE`, `_URL_BARE_TOKEN_RE`, `_is_userinfo_placeholder`: passwords and bare tokens in URL userinfo; `rediss`/`amqps` in DSNs)
- `server/vision_input.py` (`is_size_error`, `parse_payload_limit_bytes`, `shrink_target`, `shrink_images`): `agent/conversation_compression_image_shrink.py` (`parse_payload_limit_bytes`, `_water_fill_per_image_budget`, `compute_payload_image_target_bytes`: an image request rejected for its size is retried once with smaller images instead of dropping them)
- `server/vision_input.py` (`_TOKEN_CAP`, `_BYTE_QUANTITY`, `_BODY_TOO_LARGE`, `_THROTTLE` in `is_size_error`): `agent/error_classifier.py` (`_TOKEN_COUNT`, `_BYTE_QUANTITY`, the 413 handler: a 413 over a token or rate limit is not a byte cap, so no image shrink)
