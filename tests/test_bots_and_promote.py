"""Offline tests for bots domain, granular promote_member, backfill_reserve_bots,
and Planfix bot-reply error detection.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.bots import (
    BotAddResult,
    BotBindResult,
    BotInfo,
    add_bot_to_chat,
    bind_bot_command,
    detect_bot_reply_error,
    normalize_bot_ref,
)
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import (
    AccessConfig,
    AccessRule,
    PlanfixPluginConfig,
)
from telegram_assistant.entities import EntityRef, ResolvedEntity
from telegram_assistant.groups import (
    BackfillReserveBotsRequest,
    backfill_reserve_bots,
)
from telegram_assistant.members import (
    MemberAlreadyPresentError,
    MemberPrivacyError,
    MemberPromoteResult,
    Participant,
    promote_member,
)
from telegram_assistant.members.listing import MemberListResult
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence import OperationStore
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.plugins.planfix import PlanfixPlugin
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    InviteOnlyViolationError,
    PeerFloodAccountError,
)
from telegram_assistant.topics import TopicSummary
from telegram_assistant.worker.queue import FloodWaitError
from tests.test_dry_run_contract import assert_dry_run_envelope


class _FakeAlertSink:
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


class _FakeResolver:
    def __init__(self, mapping: dict[object, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: object) -> ResolvedEntity:
        if ref in self._mapping:
            cid = self._mapping[ref]
            return ResolvedEntity(chat_id=cid, title=f"Chat {cid}", kind="supergroup")
        raise LookupError(f"unknown {ref!r}")


def _make_authorizer(chat_id: int, permission: str) -> Authorizer:
    canonical_id = EntityRef.parse(chat_id).numeric_id
    return Authorizer(
        AccessConfig(rules=[AccessRule(chat="allowed_chat", permission=permission)]),  # type: ignore[arg-type]
        resolver=_FakeResolver({"allowed_chat": canonical_id}),
    )


class _FakeBotBackend:
    def __init__(
        self,
        *,
        bot_infos: dict[str, BotInfo] | None = None,
        already_present: set[str] | None = None,
        fail_add: BaseException | None = None,
        fail_promote: BaseException | None = None,
        recent_polls: list[list[dict[str, Any]]] | None = None,
        topics: list[TopicSummary] | None = None,
        delete_error: BaseException | None = None,
        next_msg_id: int = 100,
    ) -> None:
        self._bot_infos = bot_infos or {}
        self._already_present = already_present or set()
        self._fail_add = fail_add
        self._fail_promote = fail_promote
        self._recent_polls = list(recent_polls) if recent_polls is not None else [[]]
        self._topics = topics or []
        self._delete_error = delete_error
        self._next_msg_id = next_msg_id

        self.resolved_bots: list[str | int] = []
        self.added_bots: list[dict[str, Any]] = []
        self.promoted: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.recent_calls: list[dict[str, Any]] = []
        self.deleted_batches: list[tuple[int, list[int]]] = []

    async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo:
        self.resolved_bots.append(bot_ref)
        key = str(bot_ref).lower()
        if key in self._bot_infos:
            return self._bot_infos[key]
        return BotInfo(user_id=777001, username=key.lstrip("@"), first_name="Bot", is_bot=True)

    async def add_bot(
        self, *, chat_id: int, bot_ref: str | int, start_param: str | None = None
    ) -> None:
        if self._fail_add is not None:
            raise self._fail_add
        if str(bot_ref).lower() in self._already_present:
            raise MemberAlreadyPresentError("already in chat")
        self.added_bots.append(
            {"chat_id": chat_id, "bot_ref": bot_ref, "start_param": start_param}
        )

    async def promote_admin(self, **kwargs: Any) -> None:
        if self._fail_promote is not None:
            raise self._fail_promote
        self.promoted.append(kwargs)

    async def send_message(
        self, *, chat_id: int, text: str, topic_id: int | None = None
    ) -> int:
        mid = self._next_msg_id
        self._next_msg_id += 1
        self.sent_messages.append({"chat_id": chat_id, "text": text, "topic_id": topic_id, "id": mid})
        return mid

    async def get_recent_messages(
        self, *, chat_id: int, limit: int = 20, topic_id: int | None = None
    ) -> list[dict[str, Any]]:
        self.recent_calls.append({"chat_id": chat_id, "limit": limit, "topic_id": topic_id})
        if len(self._recent_polls) > 1:
            return self._recent_polls.pop(0)
        return list(self._recent_polls[0])

    async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
        if self._delete_error is not None:
            raise self._delete_error
        self.deleted_batches.append((chat_id, [int(m) for m in message_ids]))

    async def list_topics(self, *, chat_id: int) -> list[TopicSummary]:
        return list(self._topics)


class _FakeTelethonClient:
    def __init__(
        self,
        *,
        entity: Any = None,
        response: Any = None,
        responses: list[Any] | None = None,
        error: BaseException | None = None,
        messages: list[Any] | None = None,
    ) -> None:
        self._entity = entity
        self._response = response
        self._responses = list(responses) if responses is not None else None
        self._error = error
        self._messages = list(messages or [])
        self.calls: list[Any] = []
        self.entities_requested: list[Any] = []
        self.sent: list[tuple[Any, str, dict[str, Any]]] = []
        self.deleted: list[tuple[Any, list[int]]] = []

    async def get_entity(self, ref: Any) -> Any:
        self.entities_requested.append(ref)
        if self._error is not None:
            raise self._error
        return self._entity

    async def get_input_entity(self, ref: Any) -> Any:
        self.entities_requested.append(ref)
        if self._error is not None and not self.calls:
            # Allow __call__ tests when error is meant for RPC, or raise if no response
            pass
        return SimpleNamespace(ref=ref)

    async def __call__(self, request: Any) -> Any:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        if self._responses is not None and self._responses:
            return self._responses.pop(0)
        return self._response

    async def send_message(self, peer: Any, text: str, **kwargs: Any) -> Any:
        if self._error is not None:
            raise self._error
        self.sent.append((peer, text, kwargs))
        return SimpleNamespace(id=501)

    async def iter_messages(self, peer: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        if self._error is not None:
            raise self._error
        for msg in self._messages:
            yield msg

    async def delete_messages(self, peer: Any, ids: list[int]) -> None:
        if self._error is not None:
            raise self._error
        self.deleted.append((peer, list(ids)))


# ---------------------------------------------------------------------------
# 1. Bot reference validation & reply error detection
# ---------------------------------------------------------------------------


def test_normalize_bot_ref_accepts_usernames_and_numeric_ids() -> None:
    assert normalize_bot_ref("@PlanFix_Bot") == "@planfix_bot"
    assert normalize_bot_ref("planfix_bot") == "@planfix_bot"
    assert normalize_bot_ref("123456789") == "123456789"
    assert normalize_bot_ref(123456789) == "123456789"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "   ",
        None,
        True,
        -100123456,
        "-100123456",
        0,
        "+79991234567",
        "+1 555-0100",
        "8 (999) 123-45-67",
        "79991234567",
        "89991234567",
        "https://t.me/+79991234567",
    ],
)
def test_normalize_bot_ref_rejects_phones_and_invalid_inputs(bad_ref: Any) -> None:
    with pytest.raises(ValueError):
        normalize_bot_ref(bad_ref)


def test_detect_bot_reply_error_matches_ru_and_en_markers() -> None:
    assert detect_bot_reply_error("Команда доступна только сотрудникам") is not None
    assert detect_bot_reply_error("Задача не найдена") is not None
    assert detect_bot_reply_error("Task not found") is not None
    assert detect_bot_reply_error("Ошибка привязки чата") is not None
    assert detect_bot_reply_error("Unexpected error occurred") is not None
    assert detect_bot_reply_error("Access denied") is not None
    assert detect_bot_reply_error("Функция недоступна для вашего тарифа") is not None
    assert detect_bot_reply_error("403 Forbidden") is not None
    assert detect_bot_reply_error("Operation failed") is not None

    assert detect_bot_reply_error(None) is None
    assert detect_bot_reply_error("") is None
    assert detect_bot_reply_error("ok") is None
    assert detect_bot_reply_error("Задача #123 успешно привязана") is None


# ---------------------------------------------------------------------------
# 2. add_bot_to_chat & TelethonBotBackend
# ---------------------------------------------------------------------------


async def test_add_bot_to_chat_authorizer_resolver_and_invite_only(
    minimal_config_yaml: str,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.invite_only = True
    resolver = _FakeResolver({"Client Chat": -10077})
    read_auth = _make_authorizer(-10077, "read")
    write_auth = _make_authorizer(-10077, "write")

    backend = _FakeBotBackend(
        bot_infos={
            "@custom_bot": BotInfo(user_id=9001, username="custom_bot", is_bot=True),
            "@human_user": BotInfo(user_id=9002, username="human_user", is_bot=False),
        }
    )

    with pytest.raises(AccessDenied):
        await add_bot_to_chat(
            "Client Chat",
            "@custom_bot",
            backend=backend,
            authorizer=read_auth,
            resolver=resolver,
            config=cfg.telegram,
        )
    assert backend.resolved_bots == []

    # Even with invite_only=True, a verified bot (is_bot=True) NOT in reserves is allowed.
    res = await add_bot_to_chat(
        "Client Chat",
        "@custom_bot",
        backend=backend,
        start_param="bind_42",
        as_admin=True,
        post_messages=True,
        delete_messages=False,
        rank="helper",
        authorizer=write_auth,
        resolver=resolver,
        config=cfg.telegram,
    )
    assert isinstance(res, BotAddResult)
    assert res.chat_id == -10077
    assert res.bot == "@custom_bot"
    assert res.added is True
    assert res.promoted is True
    assert res.start_param == "bind_42"
    assert res.rank == "helper"
    assert res.rights["post_messages"] is True
    assert res.rights["delete_messages"] is False
    assert backend.added_bots == [
        {"chat_id": -10077, "bot_ref": "@custom_bot", "start_param": "bind_42"}
    ]
    assert backend.promoted[0]["rank"] == "helper"
    assert backend.promoted[0]["post_messages"] is True
    assert backend.promoted[0]["delete_messages"] is False

    # A non-bot outside reserves is rejected under invite_only=True.
    with pytest.raises(InviteOnlyViolationError):
        await add_bot_to_chat(
            -10077,
            "@human_user",
            backend=backend,
            authorizer=write_auth,
            config=cfg.telegram,
        )


async def test_add_bot_to_chat_already_present_still_promotes_and_dry_run() -> None:
    backend = _FakeBotBackend(already_present={"@planfix_bot"})
    auth = _make_authorizer(-1001, "write")

    dry = await add_bot_to_chat(
        -1001,
        "@planfix_bot",
        backend=backend,
        as_admin=True,
        dry_run=True,
        authorizer=auth,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="bots.add", resolved_keys=("chat_id", "bot"))
    assert backend.resolved_bots == []

    res = await add_bot_to_chat(
        -1001,
        "@planfix_bot",
        backend=backend,
        as_admin=True,
        authorizer=auth,
    )
    assert isinstance(res, BotAddResult)
    assert res.added is False
    assert res.already_present is True
    assert res.promoted is True
    assert res.rank == "bot"
    assert len(backend.promoted) == 1


async def test_add_bot_to_chat_safety_error_quarantines_and_alerts(tmp_path: Path) -> None:
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    backend = _FakeBotBackend(
        fail_add=PeerFloodAccountError("PEER_FLOOD", account_id="acc_bot")
    )

    with pytest.raises(PeerFloodAccountError):
        await add_bot_to_chat(
            -1001,
            "@helper_bot",
            backend=backend,
            rate_gate=rate_gate,
            alert_sink=alerts,
            account_id="acc_bot",
        )

    assert rate_gate.is_quarantined("acc_bot") is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is AlertType.ACCOUNT_PEER_FLOOD


async def test_telethon_bot_backend_start_bot_invite_and_errors() -> None:
    client = _FakeTelethonClient(
        entity=SimpleNamespace(id=555001, username="planfix_bot", first_name="Planfix", bot=True),
        response=SimpleNamespace(missing_invitees=[]),
    )
    backend = TelethonBotBackend(client, account_id="acc1")

    info = await backend.resolve_bot_info("@planfix_bot")
    assert info == BotInfo(
        user_id=555001, username="planfix_bot", first_name="Planfix", is_bot=True
    )

    # With start_param -> StartBotRequest
    await backend.add_bot(chat_id=-1001, bot_ref="@planfix_bot", start_param="ref1")
    assert type(client.calls[0]).__name__ == "StartBotRequest"
    assert client.calls[0].start_param == "ref1"

    # Without start_param -> InviteToChannelRequest
    await backend.add_bot(chat_id=-1001, bot_ref="@planfix_bot", start_param=None)
    assert type(client.calls[1]).__name__ == "InviteToChannelRequest"

    # Granular promote_admin -> EditAdminRequest
    await backend.promote_admin(
        chat_id=-1001,
        user="@planfix_bot",
        post_messages=True,
        manage_topics=False,
        rank="bot",
    )
    req = client.calls[2]
    assert type(req).__name__ == "EditAdminRequest"
    assert req.admin_rights.post_messages is True
    assert req.admin_rights.manage_topics is False
    assert req.rank == "bot"

    # missing_invitees -> MemberPrivacyError
    missing_client = _FakeTelethonClient(
        response=SimpleNamespace(
            missing_invitees=[SimpleNamespace(user_id=555001, premium_would_allow_invite=False)]
        )
    )
    with pytest.raises(MemberPrivacyError, match="missing_invitees"):
        await TelethonBotBackend(missing_client).add_bot(chat_id=-1001, bot_ref="@planfix_bot")

    # FloodWaitError & PeerFloodError translation
    fw_cls = type("FloodWaitError", (Exception,), {"seconds": 17})
    with pytest.raises(FloodWaitError) as fw_info:
        await TelethonBotBackend(_FakeTelethonClient(error=fw_cls("wait"))).add_bot(
            chat_id=-1001, bot_ref="@planfix_bot"
        )
    assert fw_info.value.seconds == 17.0

    pf_cls = type("PeerFloodError", (Exception,), {})
    with pytest.raises(PeerFloodAccountError) as pf_info:
        await TelethonBotBackend(
            _FakeTelethonClient(error=pf_cls("PEER_FLOOD")), account_id="acc_pf"
        ).add_bot(chat_id=-1001, bot_ref="@planfix_bot")
    assert pf_info.value.account_id == "acc_pf"


# ---------------------------------------------------------------------------
# 3. bind_bot_command
# ---------------------------------------------------------------------------


async def test_bind_bot_command_polls_detects_error_and_cleans_up_with_delay(
    minimal_config_yaml: str,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    # First poll: no reply yet; second poll: bot reply with Russian denial
    backend = _FakeBotBackend(
        recent_polls=[
            [{"id": 100, "sender_username": "me", "reply_to_msg_id": 77, "text": "/task 123"}],
            [
                {"id": 100, "sender_username": "me", "reply_to_msg_id": 77, "text": "/task 123"},
                {
                    "id": 101,
                    "sender_username": "planfix_bot",
                    "reply_to_msg_id": 77,
                    "text": "Команда доступна только сотрудникам",
                },
            ],
        ],
        topics=[TopicSummary(topic_id=77, title="Billing")],
        next_msg_id=100,
    )
    auth = _make_authorizer(-10055, "write")

    res = await bind_bot_command(
        -10055,
        "/task 123",
        backend=backend,
        topic_name="Billing",
        wait_seconds=2.0,
        cleanup=True,
        cleanup_delay_seconds=3.5,
        cleanup_jitter_ratio=0.0,
        authorizer=auth,
        config=cfg,
        sleep=_fake_sleep,
    )
    assert isinstance(res, BotBindResult)
    assert res.chat_id == -10055
    assert res.topic_id == 77
    assert res.bot == "@planfix_bot"
    assert res.command == "/task 123"
    assert res.command_message_id == 100
    assert res.reply_received is True
    assert res.reply_message_id == 101
    assert res.reply_text == "Команда доступна только сотрудникам"
    assert res.looks_like_error is True
    assert res.error_reason is not None
    assert res.cleaned_up is True
    assert any(s["step"] == "bot_reply_warning" for s in res.skipped)
    assert backend.recent_calls[0]["topic_id"] == 77
    assert backend.deleted_batches == [(-10055, [100, 101])]
    # 1.0s poll sleep + 3.5s cleanup delay
    assert sleeps == [1.0, 3.5]


async def test_bind_bot_command_dry_run_and_validation() -> None:
    backend = _FakeBotBackend()
    auth = _make_authorizer(-1001, "write")

    dry = await bind_bot_command(
        -1001,
        "/status@planfix_bot",
        backend=backend,
        topic_id=12,
        cleanup=True,
        dry_run=True,
        authorizer=auth,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry, command="bots.bind", resolved_keys=("chat_id", "topic_id", "bot", "command")
    )
    assert dry["resolved"]["bot"] == "@planfix_bot"
    assert backend.sent_messages == []

    with pytest.raises(ValueError, match="not both"):
        await bind_bot_command(
            -1001,
            "/task 1",
            backend=backend,
            topic_id=1,
            topic_name="General",
        )


# ---------------------------------------------------------------------------
# 4. Granular members.promote_member & protected accounts
# ---------------------------------------------------------------------------


async def test_promote_member_granular_rights_protected_account_and_telethon(
    tmp_path: Path,
) -> None:
    client = _FakeTelethonClient()
    telethon_backend = TelethonMemberBackend(client)
    write_auth = _make_authorizer(-10088, "write")

    # Protected account (@planfix_bot) can be promoted freely without --force.
    res = await promote_member(
        backend=telethon_backend,
        chat_id=-10088,
        user="@planfix_bot",
        change_info=False,
        post_messages=True,
        edit_messages=True,
        delete_messages=True,
        ban_users=False,
        invite_users=False,
        pin_messages=True,
        manage_topics=True,
        manage_call=False,
        add_admins=False,
        anonymous=False,
        other=False,
        rank="bot-admin",
        authorizer=write_auth,
    )
    assert isinstance(res, MemberPromoteResult)
    assert res.action == "promoted"
    assert res.details["post_messages"] is True
    assert res.details["ban_users"] is False
    assert res.details["rank"] == "bot-admin"

    edit_req = client.calls[0]
    assert edit_req.admin_rights.change_info is False
    assert edit_req.admin_rights.post_messages is True
    assert edit_req.admin_rights.edit_messages is True
    assert edit_req.admin_rights.ban_users is False
    assert edit_req.admin_rights.manage_call is False
    assert edit_req.admin_rights.other is False
    assert edit_req.rank == "bot-admin"

    # AccountSafetyError records quarantine & emits alert.
    pf_cls = type("PeerFloodError", (Exception,), {})
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    with pytest.raises(PeerFloodAccountError):
        await promote_member(
            backend=TelethonMemberBackend(_FakeTelethonClient(error=pf_cls("PEER_FLOOD"))),
            chat_id=-10088,
            user="@planfix_bot",
            rate_gate=rate_gate,
            alert_sink=alerts,
            account_id="acc_prom",
        )
    assert rate_gate.is_quarantined("acc_prom") is True
    assert alerts.events[0].type is AlertType.ACCOUNT_PEER_FLOOD


# ---------------------------------------------------------------------------
# 5. groups.backfill_reserve_bots
# ---------------------------------------------------------------------------


class _FakeGroupBackfillBackend:
    def __init__(
        self,
        *,
        existing_chats: set[int] | None = None,
        fail_on_add: dict[str, BaseException] | None = None,
    ) -> None:
        self._existing_chats = existing_chats
        self._fail_on_add = fail_on_add or {}
        self.added: list[tuple[int, str]] = []
        self.promoted: list[dict[str, Any]] = []

    async def create_supergroup(self, *, title: str, about: str | None, enable_topics: bool) -> int:
        return -1001

    async def add_member(self, *, chat_id: int, user: str) -> None:
        if user in self._fail_on_add:
            raise self._fail_on_add[user]
        self.added.append((chat_id, user))

    async def import_contact(self, *, phone: str, first_name: str, last_name: str = "") -> int | None:
        return None

    async def promote_admin(self, **kwargs: Any) -> None:
        self.promoted.append(kwargs)

    async def create_invite_link(self, *, chat_id: int) -> str:
        return "https://t.me/+x"

    async def send_message(self, *, chat_id: int, text: str) -> int:
        return 1

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        return None

    async def set_title(self, *, chat_id: int, title: str) -> None:
        return None

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        return False

    async def chat_exists(self, *, chat_id: int) -> bool:
        if self._existing_chats is None:
            return True
        return chat_id in self._existing_chats

    async def set_default_permissions(
        self, *, chat_id: int, allow_create_topics: bool, allow_pin_messages: bool
    ) -> None:
        return None

    async def get_recent_messages(self, *, chat_id: int, limit: int) -> list[dict[str, Any]]:
        return []

    async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
        return None


class _FakeMemberListBackend:
    def __init__(self, participants: dict[tuple[int, str], Participant]) -> None:
        self._participants = participants

    async def list_participants(
        self, *, chat_id: int, limit: int, query: str | None, filter: str
    ) -> MemberListResult:
        raise NotImplementedError

    async def get_participant(self, *, chat_id: int, user: str) -> Participant | None:
        return self._participants.get((chat_id, user.lower()))


async def test_backfill_reserve_bots_store_dry_run_live_and_safety_abort(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_members = ["@planfix_bot", "@helper_bot"]
    store = OperationStore(tmp_path / "state.db")

    for ext_ref, cid in ((1, -1001), (2, -1002)):
        op = store.begin_operation(
            operation_type="group_create",
            idempotency_key=f"group_create:external_ref={ext_ref}",
            request_payload={"title": f"G{ext_ref}"},
        )
        store.complete_operation(op.operation.id, {"telegram_chat_id": cid, "title": f"G{ext_ref}"})

    list_backend = _FakeMemberListBackend(
        {
            (-1001, "@planfix_bot"): Participant(1, "planfix_bot", "PF", None, True, "member"),
            (-1002, "@helper_bot"): Participant(2, "helper_bot", "HB", None, True, "left"),
        }
    )
    backend = _FakeGroupBackfillBackend()
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    dry = await backfill_reserve_bots(
        backend=backend,
        config=cfg.telegram,
        store=store,
        member_list_backend=list_backend,
        request=BackfillReserveBotsRequest(dry_run=True, group_delay_seconds=5.0),
        sleep=_fake_sleep,
    )
    assert dry.dry_run is True
    assert dry.chats_checked == 2
    assert dry.already_member == 1
    assert dry.would_change == 3
    assert backend.added == []
    assert sleeps == []

    live = await backfill_reserve_bots(
        backend=backend,
        config=cfg.telegram,
        store=store,
        member_list_backend=list_backend,
        request=BackfillReserveBotsRequest(
            dry_run=False, step_delay_seconds=1.5, group_delay_seconds=5.0
        ),
        sleep=_fake_sleep,
    )
    assert live.added == 3
    assert live.already_member == 1
    assert live.failed == 0
    assert backend.added == [
        (-1001, "@helper_bot"),
        (-1002, "@planfix_bot"),
        (-1002, "@helper_bot"),
    ]
    # 5.0s between chats, 1.5s between the two adds in -1002
    assert sleeps == [5.0, 1.5]

    # AccountSafetyError aborts immediately and quarantines/alerts
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    safety_backend = _FakeGroupBackfillBackend(
        fail_on_add={"@planfix_bot": AccountFrozenError("FROZEN_METHOD_INVALID", account_id="acc_b")}
    )
    with pytest.raises(AccountFrozenError):
        await backfill_reserve_bots(
            backend=safety_backend,
            config=cfg.telegram,
            request=BackfillReserveBotsRequest(chat_ids=[-1001, -1002]),
            rate_gate=rate_gate,
            alert_sink=alerts,
            account_id="acc_b",
        )
    assert rate_gate.is_quarantined("acc_b") is True
    assert alerts.events[0].type is AlertType.ACCOUNT_FROZEN


# ---------------------------------------------------------------------------
# 6. Planfix cleanup bot-reply error detection
# ---------------------------------------------------------------------------


async def test_planfix_cleanup_logs_warning_and_records_skipped_before_deleting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    events: list[str] = []

    class _Backend:
        async def send_message(self, *, chat_id: int, text: str) -> int:
            events.append("send")
            return 200

        async def get_recent_messages(self, *, chat_id: int, limit: int) -> list[dict[str, Any]]:
            return [
                {"id": 199, "sender_username": "planfix_bot", "reply_to_msg_id": None, "text": "welcome"},
                {"id": 200, "sender_username": "me", "reply_to_msg_id": None, "text": "/task 999"},
                {
                    "id": 201,
                    "sender_username": "planfix_bot",
                    "reply_to_msg_id": 200,
                    "text": "Команда доступна только сотрудникам",
                },
            ]

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            # By the time delete_messages runs, skipped already contains bot_reply_warning.
            assert any(s.get("step") == "bot_reply_warning" for s in skipped)
            events.append(f"delete:{sorted(int(m) for m in message_ids)}")

    plugin = PlanfixPlugin(
        PlanfixPluginConfig(enabled=True, cleanup_messages=True, task_reply_wait_seconds=0)
    )
    skipped: list[dict[str, Any]] = []
    sent = await plugin.after_group_create(
        backend=_Backend(),
        chat_id=-1001,
        external_ref=999,
        members_added=["@planfix_bot"],
        skipped=skipped,
    )

    assert sent is True
    assert events == ["send", "delete:[199, 200, 201]"]
    warnings = [s for s in skipped if s.get("step") == "bot_reply_warning"]
    assert len(warnings) == 1
    assert warnings[0]["reply_text"] == "Команда доступна только сотрудникам"
    assert "только сотрудникам" in warnings[0]["reason"]
    captured = capsys.readouterr()
    assert "planfix bot reply indicates error" in captured.err
