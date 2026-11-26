"""Tests for the LINE platform adapter plugin.

Covers LINE adapter behavior from the PR review:

1. webhook signature verification (HMAC-SHA256, base64) + tampering rejection
2. inbound chat-id resolution for user / group / room sources
3. three-allowlist gating (users / groups / rooms / allow_all)
4. inbound dedup via webhookEventId
5. RequestCache state machine (PENDING → READY → DELIVERED, ERROR)
6. Markdown stripping with URL preservation + LINE-sized chunking
7. inbound media normalization to gateway message types and MIME metadata
8. send routing: reply token preferred → push fallback → batched at 5/call
9. register() metadata + standalone_send shape
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import base64
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.gateway._plugin_adapter_loader import load_plugin_adapter

# Load plugins/platforms/line/adapter.py under plugin_adapter_line so it
# cannot collide with sibling platform-plugin tests in the same process.
_line = load_plugin_adapter("line")

verify_line_signature = _line.verify_line_signature
strip_markdown_preserving_urls = _line.strip_markdown_preserving_urls
split_for_line = _line.split_for_line
build_postback_button_message = _line.build_postback_button_message
_resolve_chat = _line._resolve_chat
_allowed_for_source = _line._allowed_for_source
RequestCache = _line.RequestCache
State = _line.State
LineAdapter = _line.LineAdapter
register = _line.register
check_requirements = _line.check_requirements
validate_config = _line.validate_config
_standalone_send = _line._standalone_send
_env_enablement = _line._env_enablement
_line_ingestion_payload = _line._line_ingestion_payload
_line_mentions_self = _line._line_mentions_self
_strip_self_mention = _line._strip_self_mention
check_file_extension = _line.check_file_extension
is_supported_file_type = _line.is_supported_file_type
get_file_extension = _line.get_file_extension


# ---------------------------------------------------------------------------
# 1. Signature verification
# ---------------------------------------------------------------------------

class TestSignature:

    def _sign(self, body: bytes, secret: str) -> str:
        digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
        return base64.b64encode(digest).decode()


    def test_wrong_secret_rejected(self):
        body = b'{"events": []}'
        sig = self._sign(body, "secret")
        assert not verify_line_signature(body, sig, "different")


    def test_empty_secret_rejected(self):
        assert not verify_line_signature(b"x", "AAAA", "")


# ---------------------------------------------------------------------------
# 2. Chat-id / source resolution
# ---------------------------------------------------------------------------

class TestSourceResolution:

    def test_user_source(self):
        chat_id, ctype = _resolve_chat({"type": "user", "userId": "U123"})
        assert chat_id == "U123"
        assert ctype == "dm"

    def test_group_source(self):
        chat_id, ctype = _resolve_chat({"type": "group", "groupId": "C456", "userId": "U123"})
        assert chat_id == "C456"
        assert ctype == "group"


# ---------------------------------------------------------------------------
# 3. Three-allowlist gating
# ---------------------------------------------------------------------------

class TestAllowlist:

    def test_allow_all_short_circuits(self):
        for src in [
            {"type": "user", "userId": "Ufoo"},
            {"type": "group", "groupId": "Cfoo"},
            {"type": "room", "roomId": "Rfoo"},
        ]:
            assert _allowed_for_source(src, allow_all=True, user_ids=set(), group_ids=set(), room_ids=set())

    def test_user_in_allowlist_passes(self):
        src = {"type": "user", "userId": "Uok"}
        assert _allowed_for_source(src, allow_all=False, user_ids={"Uok"}, group_ids=set(), room_ids=set())


class TestGroupForwardAndMentionGate:
    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        monkeypatch.setattr(_line, "LINE_GROUP_QA_ALLOWLIST", {"Cqa", "Rqa"})
        from gateway.config import PlatformConfig

        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad.handle_message = AsyncMock()
        return ad

    @staticmethod
    def _event(*, source_type="group", chat_id="Cqa", mention=False, text="hello"):
        source_id_key = "groupId" if source_type == "group" else "roomId"
        message = {"id": "msg-1", "type": "text", "text": text}
        if mention:
            message["mention"] = {
                "mentionees": [{"index": 0, "length": 4, "isSelf": True}]
            }
        return {
            "type": "message",
            "webhookEventId": f"evt-{source_type}-{chat_id}-{mention}",
            "replyToken": "reply-token",
            "source": {"type": source_type, source_id_key: chat_id, "userId": "Uasker"},
            "message": message,
        }

    def test_plain_group_is_forwarded_before_allowlist_but_not_sent_to_agent(
        self, adapter, monkeypatch
    ):
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)

        event = self._event(chat_id="Cnot-in-line-allowed-groups")
        async def dispatch():
            await adapter._dispatch_event(event, destination="Udestination")
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "Udestination")
        adapter.handle_message.assert_not_awaited()

    @pytest.mark.parametrize("source_type,chat_id", [("group", "Cqa"), ("room", "Rqa")])
    def test_allowlisted_self_mention_is_forwarded_and_cleaned_for_agent(
        self, adapter, monkeypatch, source_type, chat_id
    ):
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)
        event = self._event(
            source_type=source_type,
            chat_id=chat_id,
            mention=True,
            text="@bot 請摘要",
        )

        async def dispatch():
            await adapter._dispatch_event(event, destination="Udestination")
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "Udestination")
        adapter.handle_message.assert_awaited_once()
        message_event = adapter.handle_message.await_args.args[0]
        assert message_event.text == "請摘要"
        assert message_event.source.chat_id == chat_id
        assert event["message"]["text"] == "@bot 請摘要"

    def test_self_mention_outside_group_qa_allowlist_only_forwards(
        self, adapter, monkeypatch
    ):
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)

        event = self._event(chat_id="Cblocked", mention=True, text="@bot secret")
        async def dispatch():
            await adapter._dispatch_event(event)
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "")
        adapter.handle_message.assert_not_awaited()

    def test_ingestion_payload_matches_channel_gateway_schema(self):
        event = self._event()
        assert _line_ingestion_payload(event, "Udestination") == {
            "events": [event],
            "destination": "Udestination",
        }
        assert _line_ingestion_payload(event, "") == {"events": [event]}

    def test_ingestion_forward_uses_internal_secret_header(self, monkeypatch):
        import sys
        from types import SimpleNamespace

        calls = []

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            def post(self, url, **kwargs):
                calls.append((url, kwargs))
                return Response()

        fake_aiohttp = SimpleNamespace(
            ClientTimeout=lambda **kwargs: kwargs,
            ClientSession=lambda **_kwargs: Session(),
        )
        monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)
        monkeypatch.setattr(_line, "LINE_INGESTION_FORWARD_URL", "http://ingest/internal/line-events")
        monkeypatch.setattr(_line, "LINE_INGESTION_INTERNAL_SECRET", "test-secret")
        event = self._event()

        assert asyncio.run(
            _line._forward_line_ingestion_event(event, "Udestination")
        )
        assert calls == [(
            "http://ingest/internal/line-events",
            {
                "json": {"events": [event], "destination": "Udestination"},
                "headers": {"X-Internal-Secret": "test-secret"},
            },
        )]

    def test_self_mention_helpers_match_line_spans(self, monkeypatch):
        monkeypatch.setattr(_line, "LINE_BOT_USER_ID", "Ubot")
        event = self._event(text="前面 @bot 後面")
        event["message"]["mention"] = {
            "mentionees": [{"index": 3, "length": 4, "userId": "Ubot"}]
        }

        assert _line_mentions_self(event)
        assert _strip_self_mention(event) == "前面  後面"

    def test_group_qa_allow_all_lets_non_allowlisted_group_trigger(self, adapter, monkeypatch):
        """ALLOW_ALL=true: a group NOT in the allowlist that @mentions the bot
        must still trigger handle_message."""
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)
        adapter.group_qa_allow_all = True

        event = self._event(chat_id="Cbrand-new-group", mention=True, text="@bot 幫我摘要")

        async def dispatch():
            await adapter._dispatch_event(event, destination="Udestination")
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "Udestination")
        adapter.handle_message.assert_awaited_once()
        message_event = adapter.handle_message.await_args.args[0]
        assert message_event.text == "幫我摘要"
        assert message_event.source.chat_id == "Cbrand-new-group"

    def test_group_qa_allow_all_still_requires_mention(self, adapter, monkeypatch):
        """ALLOW_ALL=true: a group NOT in the allowlist that does NOT @mention
        the bot must only be forwarded, never sent to the agent."""
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)
        adapter.group_qa_allow_all = True

        event = self._event(chat_id="Cbrand-new-group", mention=False, text="大家好")

        async def dispatch():
            await adapter._dispatch_event(event, destination="Udestination")
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "Udestination")
        adapter.handle_message.assert_not_awaited()

    def test_group_qa_allow_all_false_preserves_existing_behavior(self, adapter, monkeypatch):
        """ALLOW_ALL unset (default): a group NOT in the allowlist that @mentions
        the bot is forwarded but NOT sent to the agent — same as before."""
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)
        adapter.group_qa_allow_all = False

        event = self._event(chat_id="Cblocked", mention=True, text="@bot secret")

        async def dispatch():
            await adapter._dispatch_event(event)
            await asyncio.sleep(0)

        asyncio.run(dispatch())

        forward.assert_awaited_once_with(event, "")
        adapter.handle_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3b. Group follow-up window
# ---------------------------------------------------------------------------

class TestGroupFollowupWindow:
    """Tests for the per-(chat_id, user_id) follow-up window.

    When a user @mentions the bot in a group, a time window opens during
    which their subsequent non-@mentioned messages are treated as
    conversation continuations.  The window is per-user — a different user
    in the same group cannot piggyback.  Each dispatch resets the window.
    0 seconds = disabled (back to "always need @").
    """

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        monkeypatch.delenv("LINE_GROUP_FOLLOWUP_WINDOW_SECONDS", raising=False)
        monkeypatch.setattr(_line, "LINE_GROUP_QA_ALLOWLIST", {"Cqa"})
        from gateway.config import PlatformConfig

        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad.handle_message = AsyncMock()
        return ad

    @staticmethod
    def _event(*, chat_id="Cqa", user_id="Ua", mention=False, text="hello",
               event_id=None):
        message = {"id": "msg-1", "type": "text", "text": text}
        if mention:
            message["mention"] = {
                "mentionees": [{"index": 0, "length": 4, "isSelf": True}]
            }
        return {
            "type": "message",
            "webhookEventId": event_id or f"evt-{chat_id}-{user_id}-{mention}-{text}",
            "replyToken": "reply-token",
            "source": {"type": "group", "groupId": chat_id, "userId": user_id},
            "message": message,
        }

    @staticmethod
    def _dispatch_and_wait(adapter, event, destination="Udestination"):
        async def _run():
            await adapter._dispatch_event(event, destination=destination)
            await asyncio.sleep(0)
        asyncio.run(_run())

    def test_mention_opens_window_then_followup_without_mention_is_dispatched(
        self, adapter, monkeypatch
    ):
        """@mention派工後，同一人同群組沒有 @ 的後續訊息會被派工"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 600

        event1 = self._event(mention=True, text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        event2 = self._event(mention=False, text="補充參與者", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 2

    def test_window_expiry_blocks_followup_without_mention(
        self, adapter, monkeypatch
    ):
        """視窗過期後，沒有 @ 的訊息不再被派工"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 0.1

        event1 = self._event(mention=True, text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        time.sleep(0.3)

        event2 = self._event(mention=False, text="補充參與者", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 1

    def test_different_user_in_same_group_not_affected(
        self, adapter, monkeypatch
    ):
        """同群組但不同人的訊息，即使 A 的視窗還開著，B 沒 @ 也不會被派工"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 600

        event1 = self._event(chat_id="Cqa", user_id="Ua", mention=True,
                             text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        event2 = self._event(chat_id="Cqa", user_id="Ub", mention=False,
                             text="大家好", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 1

    def test_window_resets_on_each_mention_dispatch(
        self, adapter, monkeypatch
    ):
        """視窗會隨每次派工重新計時 (via @mention)"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 0.2

        event1 = self._event(mention=True, text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        time.sleep(0.15)

        event2 = self._event(mention=True, text="@bot 補充", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 2

        time.sleep(0.15)

        event3 = self._event(mention=False, text="補充參與者", event_id="evt-3")
        self._dispatch_and_wait(adapter, event3)
        assert adapter.handle_message.await_count == 3

    def test_window_resets_on_followup_dispatch(
        self, adapter, monkeypatch
    ):
        """視窗會隨每次派工重新計時 (via follow-up without @)"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 0.2

        event1 = self._event(mention=True, text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        time.sleep(0.15)

        event2 = self._event(mention=False, text="補充參與者", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 2

        time.sleep(0.15)

        event3 = self._event(mention=False, text="再補充", event_id="evt-3")
        self._dispatch_and_wait(adapter, event3)
        assert adapter.handle_message.await_count == 3

    def test_window_disabled_matches_existing_behavior(
        self, adapter, monkeypatch
    ):
        """LINE_GROUP_FOLLOWUP_WINDOW_SECONDS=0 時行為與現在完全相同"""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 0

        event1 = self._event(mention=True, text="@bot 請摘要", event_id="evt-1")
        self._dispatch_and_wait(adapter, event1)
        assert adapter.handle_message.await_count == 1

        event2 = self._event(mention=False, text="補充參與者", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert adapter.handle_message.await_count == 1

    def test_group_event_always_forwarded_to_ingestion(
        self, adapter, monkeypatch
    ):
        """不論視窗開或關，群組事件一律都有轉發 ingestion"""
        forward = AsyncMock(return_value=True)
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", forward)
        adapter.followup_window_seconds = 600

        event = self._event(mention=False, text="大家好", event_id="evt-1")
        self._dispatch_and_wait(adapter, event)
        forward.assert_awaited_once()
        adapter.handle_message.assert_not_awaited()

        event2 = self._event(mention=True, text="@bot 請摘要", event_id="evt-2")
        self._dispatch_and_wait(adapter, event2)
        assert forward.await_count == 2

    def test_window_does_not_affect_allowlist_outside_groups(
        self, adapter, monkeypatch
    ):
        """Follow-up window is group/room only — DM path is unaffected."""
        monkeypatch.setattr(_line, "_forward_line_ingestion_event", AsyncMock(return_value=True))
        adapter.followup_window_seconds = 600
        adapter.allow_all = True
        # DM messages go through the identity binding gate; mock it as
        # "already bound" so the message proceeds to handle_message.
        adapter._handle_identity_gate = AsyncMock(return_value=False)

        dm_event = {
            "type": "message",
            "webhookEventId": "evt-dm-1",
            "replyToken": "reply-token",
            "source": {"type": "user", "userId": "Udm"},
            "message": {"id": "msg-dm-1", "type": "text", "text": "你好"},
        }
        self._dispatch_and_wait(adapter, dm_event)
        adapter.handle_message.assert_awaited_once()

        dm_event2 = {
            "type": "message",
            "webhookEventId": "evt-dm-2",
            "replyToken": "reply-token",
            "source": {"type": "user", "userId": "Udm"},
            "message": {"id": "msg-dm-2", "type": "text", "text": "再見"},
        }
        self._dispatch_and_wait(adapter, dm_event2)
        assert adapter.handle_message.await_count == 2

    def test_prune_followup_windows_removes_expired_entries(
        self, adapter, monkeypatch
    ):
        """Expired window entries are pruned to prevent unbounded growth."""
        adapter.followup_window_seconds = 600
        adapter._followup_windows = {("Cqa", "Ua"): time.time() - 1}
        adapter._prune_followup_windows()
        assert not adapter._followup_windows

    def test_prune_followup_windows_keeps_active_entries(
        self, adapter, monkeypatch
    ):
        """Active window entries are preserved during pruning."""
        adapter.followup_window_seconds = 600
        adapter._followup_windows = {("Cqa", "Ua"): time.time() + 300}
        adapter._prune_followup_windows()
        assert ("Cqa", "Ua") in adapter._followup_windows


# ---------------------------------------------------------------------------
# 4. Inbound dedup
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 5. RequestCache state machine
# ---------------------------------------------------------------------------

class TestRequestCache:


    def test_mark_delivered_from_ready(self):
        c = RequestCache()
        rid = c.register_pending("Uchat")
        c.set_ready(rid, "x")
        c.mark_delivered(rid)
        assert c.get(rid).state is State.DELIVERED


    def test_set_ready_on_delivered_is_noop(self):
        c = RequestCache()
        rid = c.register_pending("Uchat")
        c.set_ready(rid, "first")
        c.mark_delivered(rid)
        c.set_ready(rid, "second")
        # DELIVERED is terminal — no further mutation
        assert c.get(rid).payload == "first"
        assert c.get(rid).state is State.DELIVERED


# ---------------------------------------------------------------------------
# 6. Markdown stripping + chunking
# ---------------------------------------------------------------------------

class TestMarkdownAndChunking:

    def test_bold_stripped(self):
        assert strip_markdown_preserving_urls("**hello**") == "hello"

    def test_italic_stripped(self):
        assert strip_markdown_preserving_urls("*hello*") == "hello"


    def test_split_long_chunks_at_paragraph_boundary(self):
        text = "para1\n\npara2\n\npara3"
        chunks = split_for_line(text, max_chars=8)
        assert all(len(c) <= 8 for c in chunks), chunks
        assert len(chunks) >= 2

    def test_split_caps_at_five_chunks(self):
        # 1000 paragraphs of 100 chars each — must cap at 5 LINE bubbles.
        text = "\n\n".join(["x" * 100 for _ in range(1000)])
        chunks = split_for_line(text)
        assert len(chunks) <= 5


# ---------------------------------------------------------------------------
# 7. Inbound media normalization
# ---------------------------------------------------------------------------

class TestInboundMedia:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig

        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.fetch_content = AsyncMock(return_value=b"line-bytes")
        ad.handle_message = AsyncMock()
        return ad

    def _event(self, msg_type, **message):
        payload = {"type": msg_type, "id": f"{msg_type}-1"}
        payload.update(message)
        return {
            "type": "message",
            "replyToken": "reply-token",
            "source": {"type": "group", "groupId": "Cline", "userId": "Uline"},
            "message": payload,
        }

    def _captured_event(self, adapter):
        adapter.handle_message.assert_awaited_once()
        return adapter.handle_message.await_args.args[0]

    def test_image_message_uses_photo_type_and_image_mime(self, adapter):
        with patch.object(
            _line,
            "cache_image_from_bytes_async",
            new=AsyncMock(return_value="/cache/image.jpg"),
        ) as cache:
            asyncio.run(adapter._handle_message_event(self._event("image")))

        cache.assert_awaited_once_with(b"line-bytes", ext=".jpg")
        event = self._captured_event(adapter)
        assert event.message_type is _line.MessageType.PHOTO
        assert event.media_urls == ["/cache/image.jpg"]
        assert event.media_types == ["image/jpeg"]


# ---------------------------------------------------------------------------
# 8. Send routing (reply -> push fallback, batching, system-bypass)
# ---------------------------------------------------------------------------

class TestSendRouting:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        return ad



    def test_send_caps_messages_per_call_at_five(self, adapter):
        # Build a payload that would naturally split into more than 5 LINE
        # bubbles; the chunker should cap at 5 + truncate.
        big = "\n\n".join(["x" * 4500 for _ in range(20)])
        result = asyncio.run(adapter.send("Uchat", big))
        assert result.success
        call_kwargs = adapter._client.push.call_args
        # call_args is (args, kwargs); for our send the messages are the 2nd positional
        sent_messages = call_kwargs.args[1] if call_kwargs.args else call_kwargs.kwargs.get("messages")
        # Without args, fall back to inspecting the call shape
        if sent_messages is None:
            # We invoked client.push(chat_id, messages) — check first batch
            sent_messages = adapter._client.push.call_args.args[1]
        assert len(sent_messages) <= 5

    def test_format_message_strips_markdown(self, adapter):
        out = adapter.format_message("**bold** [link](https://x.com)")
        assert "**" not in out
        assert "https://x.com" in out


# ---------------------------------------------------------------------------
# 9. Register() metadata + plugin entry points
# ---------------------------------------------------------------------------

class TestRegister:

    class _FakeCtx:
        def __init__(self):
            self.kwargs = None
            self.hooks = {}

        def register_platform(self, **kw):
            self.kwargs = kw

        def register_hook(self, name, fn):
            self.hooks[name] = fn





    def test_max_message_length_below_line_per_bubble_limit(self):
        ctx = self._FakeCtx()
        register(ctx)
        # LINE per-bubble limit is 5000; we register 4500 to leave headroom.
        assert ctx.kwargs["max_message_length"] <= 5000


class TestSlowLLMPostbackRegression:
    """#106446 — the two reporter reproductions, driven through the real ``send()`` /
    ``_handle_postback_event()`` paths with only the HTTP client mocked."""

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={"channel_access_token": "tok", "channel_secret": "sec"})
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        return ad

    def test_repro_a_heartbeat_does_not_become_the_cached_answer(self, adapter):
        # The gateway's periodic heartbeat (stamped ``_interim_send`` by ``_interim_metadata``)
        # arrives while the postback button is PENDING; the real answer follows.
        rid = adapter._cache.register_pending("Uchat")
        adapter._pending_buttons["Uchat"] = rid
        asyncio.run(adapter.send("Uchat", "⏳ Working — 3 min — iteration 1/60, research_market",
                                 metadata={"_interim_send": True}))
        assert adapter._cache.get(rid).state is State.PENDING, "heartbeat must not fill the cache"
        assert adapter._client.push.await_count == 1, "heartbeat lands as a visible bubble"
        asyncio.run(adapter.send("Uchat", "Final answer: task completed"))
        assert adapter._cache.get(rid).payload == "Final answer: task completed"

    def test_repro_b_stale_mapping_does_not_swallow_the_next_answer(self, adapter):
        # A READY entry still mapped to the chat, then a tap on a button whose entry is gone:
        # neither may absorb a later send or leave the chat stuck.
        rid = adapter._cache.register_pending("Uchat")
        adapter._cache.set_ready(rid, "Previous answer")
        adapter._pending_buttons["Uchat"] = rid
        result = asyncio.run(adapter.send("Uchat", "Answer to the NEXT user message"))
        assert result.success and adapter._client.push.await_count == 1, "next answer reaches the wire"
        assert adapter._cache.get(rid).payload == "Previous answer"
        assert "Uchat" not in adapter._pending_buttons
        # Expired button tap: user gets a notice and the dead mapping is dropped.
        adapter._pending_buttons["Uchat"] = "ghost-rid"
        asyncio.run(adapter._handle_postback_event({
            "replyToken": "reply-token", "source": {"type": "user", "userId": "Uchat"},
            "postback": {"data": json.dumps({"action": "show_response", "request_id": "ghost-rid"})}}))
        adapter._client.reply.assert_awaited_once()
        assert adapter._client.reply.await_args.args[1][0]["text"] == adapter.expired_text
        assert "Uchat" not in adapter._pending_buttons

    @staticmethod
    def _tap(adapter, chat_id, rid):
        asyncio.run(adapter._handle_postback_event({
            "replyToken": f"reply-{chat_id}", "source": {"type": "user", "userId": chat_id},
            "postback": {"data": json.dumps({"action": "show_response", "request_id": rid})}}))

    @staticmethod
    def _entry_in(adapter, state):
        rid = adapter._cache.register_pending("Uchat-a")
        if state is State.ERROR:
            adapter._cache.set_error(rid, "private error for A")
        elif state is not State.PENDING:
            adapter._cache.set_ready(rid, "private answer for A")
            if state is State.DELIVERED:
                adapter._cache.mark_delivered(rid)
        return rid

    @pytest.mark.parametrize("state", list(State))
    def test_request_id_from_another_chat_is_treated_as_unknown(self, adapter, state):
        # #38628: a request id is a routing handle — chat B replaying chat A's id
        # must not receive A's cached output nor settle A's entry.
        rid = self._entry_in(adapter, state)
        adapter._pending_buttons["Uchat-a"] = rid
        self._tap(adapter, "Uchat-b", rid)
        adapter._client.push.assert_not_awaited()
        adapter._client.reply.assert_awaited_once()
        assert adapter._client.reply.await_args.args == ("reply-Uchat-b", [{"type": "text", "text": adapter.expired_text}])
        assert adapter._cache.get(rid).state is state
        assert adapter._pending_buttons == {"Uchat-a": rid}

    def test_originating_chat_still_receives_its_cached_answer(self, adapter):
        rid = self._entry_in(adapter, State.READY)
        adapter._pending_buttons["Uchat-a"] = rid
        self._tap(adapter, "Uchat-a", rid)
        assert adapter._client.reply.await_args.args[0] == "reply-Uchat-a"
        assert adapter._client.reply.await_args.args[1][0]["text"] == "private answer for A"
        assert adapter._cache.get(rid).state is State.DELIVERED
        assert "Uchat-a" not in adapter._pending_buttons


class TestEnvEnablement:

    def test_returns_none_without_credentials(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        assert _env_enablement() is None


class TestStandaloneSend:

    def test_missing_token_returns_error(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        from gateway.config import PlatformConfig
        for extra in ({}, {"channel_access_token": "   "}):  # a blank token never reaches the push API
            result = asyncio.run(_standalone_send(PlatformConfig(enabled=True, extra=extra), "Uchat", "hi"))
            assert "missing token" in result["error"]


class TestPostbackButtonShape:

    def test_template_buttons_structure(self):
        msg = build_postback_button_message("hi", "Tap me", "rid-1")
        assert msg["type"] == "template"
        assert msg["template"]["type"] == "buttons"
        assert msg["template"]["text"] == "hi"
        actions = msg["template"]["actions"]
        assert len(actions) == 1
        assert actions[0]["type"] == "postback"
        data = json.loads(actions[0]["data"])
        assert data == {"action": "show_response", "request_id": "rid-1"}


class TestCheckRequirements:


    def test_rejects_without_secret(self, monkeypatch):
        monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "t")
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        assert not check_requirements()
        monkeypatch.setenv("LINE_CHANNEL_SECRET", "   ")
        assert not check_requirements()


class TestValidateConfig:

    def test_validates_from_extra(self):
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(
            enabled=True,
            extra={"channel_access_token": "t", "channel_secret": "s"},
        )
        assert validate_config(cfg)


class TestAdapterInit:

    @pytest.mark.asyncio
    async def test_connect_fails_when_channel_lock_held(self, monkeypatch):
        """``acquire_scoped_lock`` returns ``(acquired, existing)``; a live foreign holder must stop
        connect() before the LINE client is built (the tuple is truthy, so a bare ``if not`` never fired)."""
        import gateway.status as gateway_status
        from gateway.config import PlatformConfig

        monkeypatch.setattr(
            gateway_status, "acquire_scoped_lock",
            lambda scope, identity, metadata=None: (False, {"pid": 4242, "profile": "other"}))
        ad = LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok", "channel_secret": "sec"}))
        assert await ad.connect() is False
        assert ad._fatal_error_code == "line_lock"
        assert "other" in ad._fatal_error_message
        assert ad._client is None

    def test_init_from_config_extra(self, monkeypatch):
        for k in ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_CHANNEL_SECRET", "LINE_PORT"):
            monkeypatch.delenv(k, raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(
            enabled=True,
            extra={
                "channel_access_token": "tok",
                "channel_secret": "sec",
                "port": 7777,
                "public_url": "https://x.example.com",
                "allowed_users": ["U1", "U2"],
            },
        )
        ad = LineAdapter(cfg)
        assert ad.channel_access_token == "tok"
        assert ad.channel_secret == "sec"
        # A whitespace-only secret reads as unset, so connect fails closed instead of keying HMAC with blanks.
        # So do null and other non-strings, which must not become guessable keys like "None" or "True".
        for blank in ("   ", None, True, 0):
            assert LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": "tok",
                                                                   "channel_secret": blank})).channel_secret == ""
            assert LineAdapter(PlatformConfig(enabled=True, extra={"channel_access_token": blank,
                                                                   "channel_secret": "sec"})).channel_access_token == ""
        assert ad.webhook_port == 7777
        assert ad.public_base_url == "https://x.example.com"
        assert ad.allowed_users == {"U1", "U2"}


# ---------------------------------------------------------------------------
# 9. Inbound message-type classification
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 10. Dual-stack bind default (NS-603)
# ---------------------------------------------------------------------------

class TestDualStackBind:
    """The LINE webhook server's default bind must serve BOTH IPv4 and IPv6.

    Regression guard for the hosted LINE 502 (NS-603): Fly.io 6PN — the
    private network the edge router reverse-proxies LINE ingest over — is
    IPv6-only (``<app>.internal`` resolves to an ``fdaa:…`` address). The
    adapter used to default to ``host="0.0.0.0"`` (IPv4 only), so the
    router's dial to ``<app>.internal:8646`` hit an address nothing was
    listening on → connection refused → 502 on webhook verification.

    Mirrors gateway/platforms/webhook.py's fix (commit d542894ad):
    ``DEFAULT_HOST = None`` → asyncio binds one socket per address family.
    ``"::"`` is NOT a valid substitute (bindv6only=1 on Fly machines makes
    it IPv6-only, breaking IPv4 loopback health probes).
    """

    def _cfg(self, **extra):
        from gateway.config import PlatformConfig
        base = {"channel_access_token": "tok", "channel_secret": "sec"}
        base.update(extra)
        return PlatformConfig(enabled=True, extra=base)


    def test_empty_host_normalises_to_none(self, monkeypatch):
        monkeypatch.delenv("LINE_HOST", raising=False)
        ad = LineAdapter(self._cfg(host=""))
        assert ad.webhook_host is None


    @pytest.mark.asyncio
    async def test_default_bind_serves_both_families(self, monkeypatch):
        """Behavioural proof: host=None opens v4 AND v6 listening sockets."""
        # Guard: on IPv4-only hosts (CI runners with IPv6 disabled) the
        # dual-stack bind legitimately yields no v6 socket — that's the
        # environment, not a regression. Probe an actual ::1 bind rather
        # than trusting socket.has_ipv6 (compile-time constant).
        import socket as _socket
        if not _socket.has_ipv6:
            pytest.skip("IPv6 not supported by this Python build")
        try:
            _probe = _socket.socket(_socket.AF_INET6, _socket.SOCK_STREAM)
            try:
                _probe.bind(("::1", 0))
            finally:
                _probe.close()
        except OSError:
            pytest.skip("IPv6 stack unavailable on this host (cannot bind ::1)")
        monkeypatch.delenv("LINE_HOST", raising=False)
        ad = LineAdapter(self._cfg(port=0))
        ad._client = MagicMock()
        ad._client.get_bot_user_id = AsyncMock(return_value="Ubot")

        # Skip credential/network preamble — drive the aiohttp bind directly
        # the same way connect() does.
        from aiohttp import web
        ad._app = web.Application()
        ad._runner = web.AppRunner(ad._app)
        await ad._runner.setup()
        site = web.TCPSite(ad._runner, ad.webhook_host, 0)
        try:
            await site.start()
            addrs = list(ad._runner.addresses)
            has_v6 = any(len(a) == 4 for a in addrs)
            has_v4 = any(len(a) == 2 for a in addrs)
            assert has_v4, f"IPv4 bind missing — got {addrs}"
            assert has_v6, (
                f"IPv6 bind missing (the 6PN reachability bug, NS-603) — got {addrs}"
            )
        finally:
            await ad._runner.cleanup()


class TestMediaPublicUrlGuard:
    """Outbound media requires LINE_PUBLIC_URL whenever the bind host is not
    a publicly fetchable address — including the new dual-stack ``None``
    default and the legacy wildcard strings."""

    def _adapter(self, monkeypatch, **extra):
        from gateway.config import PlatformConfig
        monkeypatch.delenv("LINE_HOST", raising=False)
        monkeypatch.delenv("LINE_PUBLIC_URL", raising=False)
        base = {"channel_access_token": "tok", "channel_secret": "sec"}
        base.update(extra)
        return LineAdapter(PlatformConfig(enabled=True, extra=base))




    def test_send_image_blocked_without_public_url(self, monkeypatch, tmp_path):
        ad = self._adapter(monkeypatch)
        ad._client = MagicMock()
        img = tmp_path / "x.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n123")
        result = asyncio.run(ad.send_image_file("Uchat", str(img)))
        assert not result.success
        assert "LINE_PUBLIC_URL" in (result.error or "")


# ---------------------------------------------------------------------------
# 11. File extension whitelist (media.py)
# ---------------------------------------------------------------------------

class TestFileExtensionWhitelist:

    def test_supported_extensions(self):
        for ext in ("pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv"):
            assert is_supported_file_type(f"file.{ext}")

    def test_uppercase_extension_supported(self):
        assert is_supported_file_type("REPORT.PDF")

    def test_unsupported_extensions_rejected(self):
        for ext in ("exe", "sh", "bat", "py", "js", "zip", "rar", "7z", "html", "php"):
            assert not is_supported_file_type(f"malicious.{ext}")

    def test_no_extension_rejected(self):
        assert not is_supported_file_type("noextension")

    def test_none_filename_rejected(self):
        assert not is_supported_file_type(None)

    def test_empty_filename_rejected(self):
        assert not is_supported_file_type("")

    def test_get_extension_strips_dot_and_lowercases(self):
        assert get_file_extension("FILE.PDF") == "pdf"
        assert get_file_extension("noext") == ""
        assert get_file_extension(None) == ""

    def test_check_file_extension_supported(self):
        ok, msg = check_file_extension("doc.pdf")
        assert ok is True
        assert msg == ""

    def test_check_file_extension_unsupported(self):
        ok, msg = check_file_extension("malware.exe")
        assert ok is False
        assert "不支援" in msg
        assert "exe" in msg

    def test_check_file_extension_none(self):
        ok, msg = check_file_extension(None)
        assert ok is False
        assert "不支援" in msg


# ---------------------------------------------------------------------------
# 12. File message extension filtering in _handle_message_event
# ---------------------------------------------------------------------------

class TestFileExtensionFiltering:

    @pytest.fixture
    def adapter(self, monkeypatch):
        monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
        monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
        from gateway.config import PlatformConfig
        cfg = PlatformConfig(enabled=True, extra={
            "channel_access_token": "tok",
            "channel_secret": "sec",
        })
        ad = LineAdapter(cfg)
        ad._client = MagicMock()
        ad._client.fetch_content = AsyncMock(return_value=b"line-bytes")
        ad._client.reply = AsyncMock()
        ad._client.push = AsyncMock()
        ad._send_text_chunks = AsyncMock(return_value=_line.SendResult(success=True))
        ad.handle_message = AsyncMock()
        return ad

    def _file_event(self, filename):
        return {
            "type": "message",
            "replyToken": "reply-token",
            "source": {"type": "group", "groupId": "Cline", "userId": "Uline"},
            "message": {"type": "file", "id": "file-1", "fileName": filename},
        }

    def test_supported_file_downloaded_and_queued(self, adapter):
        with patch.object(_line, "cache_document_from_bytes_async",
                          new=AsyncMock(return_value="/cache/doc.pdf")) as cache:
            asyncio.run(adapter._handle_message_event(self._file_event("doc.pdf")))
        cache.assert_called_once()
        adapter.handle_message.assert_awaited_once()
        event = adapter.handle_message.await_args.args[0]
        assert event.media_urls == ["/cache/doc.pdf"]
        assert event.message_type is _line.MessageType.DOCUMENT

    def test_unsupported_file_rejected_via_direct_reply_not_llm(self, adapter):
        """Unsupported file extensions must be rejected with a direct reply,
        NOT forwarded to handle_message (which would send them to the LLM)."""
        with patch.object(_line, "cache_document_from_bytes_async", new=AsyncMock()) as cache:
            asyncio.run(adapter._handle_message_event(self._file_event("malware.exe")))
        cache.assert_not_called()
        adapter._send_text_chunks.assert_awaited_once()
        sent_args = adapter._send_text_chunks.await_args
        sent_chat_id, sent_text = sent_args.args
        sent_force = sent_args.kwargs.get("force_push")
        assert sent_chat_id == "Cline"
        assert "不支援" in sent_text
        assert "exe" in sent_text
        assert sent_force is False
        adapter.handle_message.assert_not_awaited()

    def test_unsupported_file_no_media_urls_no_llm(self, adapter):
        """No media URLs should be set and the LLM must never see the message."""
        asyncio.run(adapter._handle_message_event(self._file_event("script.sh")))
        adapter._send_text_chunks.assert_awaited_once()
        adapter.handle_message.assert_not_awaited()
