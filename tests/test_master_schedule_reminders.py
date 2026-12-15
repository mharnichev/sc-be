from __future__ import annotations

from datetime import date, datetime
from contextlib import asynccontextmanager

import pytest

from app.core.config import settings
from app.models.booking import Master, MasterAvailabilityWindow, MasterTimeBlock
from app.models.messaging import (
    Campaign,
    CampaignStatus,
    CampaignType,
    MasterScheduleReminder,
    MessageChannel,
    MessagePurpose,
    MessageTemplate,
    TelegramDeliveryAttempt,
)
from app.services.booking import KYIV_TZ
from app.services.master_schedule_reminders import MasterScheduleReminderService
from app.services.messaging import ProviderSendResult, TelegramMessageProvider


def at(day: int, hour: int, minute: int = 0, *, month: int = 9) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=KYIV_TZ)


def campaign() -> Campaign:
    item = Campaign(
        id=7,
        name="Нагадування майстрам про графік",
        type=CampaignType.master_schedule_reminder,
        status=CampaignStatus.active,
        channel=MessageChannel.telegram,
        purpose=MessagePurpose.transactional,
        metadata_json={
            "recipient": "master",
            "initial_days_before_month_end": 3,
            "initial_send_time": "10:00",
            "follow_up_send_time": "10:00",
            "follow_up_window_days": 3,
            "low_coverage_percent": 30,
            "target_coverage_percent": 50,
        },
    )
    item.template = MessageTemplate(
        name="Нагадування майстрам про графік",
        channel=MessageChannel.telegram,
        body=(
            "Привіт, {master_name}! Нагадуємо відкрити робочий час на {month_name}. "
            "Зараз відкрито {coverage_percent}%."
        ),
        is_active=True,
    )
    return item


def master() -> Master:
    return Master(
        id=11,
        full_name="Олег",
        last_name="Коваль",
        telegram_chat_id="telegram-11",
        phone="+380671112233",
        is_active=True,
    )


class RecordingTelegram(TelegramMessageProvider):
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, *, destination: str, body: str, reply_markup=None) -> ProviderSendResult:
        if self.fail:
            raise RuntimeError("telegram unavailable")
        self.sent.append((destination, body))
        return ProviderSendResult(provider_message_id="tg-1", raw_response={"ok": True})


class ScalarResult:
    def __init__(self, values):
        self.values = list(values)

    def scalars(self):
        return self

    def all(self):
        return self.values

    def scalar_one_or_none(self):
        return self.values[0] if self.values else None

    def scalar_one(self):
        return self.values[0]


class SequenceSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.added: list[object] = []
        self.commits = 0
        self.reminders = []

    async def execute(self, _statement):
        if _statement._for_update_arg is not None:
            candidates = self.added + self.reminders
            return ScalarResult([next(item for item in candidates if isinstance(item, MasterScheduleReminder))])
        rows = self.responses.pop(0)
        self.reminders.extend(item for item in rows if isinstance(item, MasterScheduleReminder))
        return ScalarResult(rows)

    def add(self, item):
        if item.id is None:
            item.id = 1
        self.added.append(item)

    async def get(self, _model, _key):
        return None

    async def flush(self):
        pass

    @asynccontextmanager
    async def begin_nested(self):
        yield self

    async def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def isolated_delivery_boundary(monkeypatch):
    # Native recovery tests cover the real journal and transaction semantics;
    # these focused tests retain schedule-window, coverage, and copy assertions.
    from app.services import telegram_delivery
    async def send(session, provider, *, key, destination, body, **kwargs):
        assert key.startswith("master-schedule:")
        await session.commit()
        result = await provider.send_message(destination=destination, body=body)
        await session.commit()
        return result
    monkeypatch.setattr(telegram_delivery, "durable_telegram_send", send)


@pytest.fixture
def no_recovery(monkeypatch):
    async def reconciled(*args):
        pass
    monkeypatch.setattr(MasterScheduleReminderService, "_reconcile_accepted", reconciled)


@pytest.mark.anyio
async def test_reconcile_accepted_batches_only_telegram_outcomes_under_reminder_locks():
    from sqlalchemy.dialects import postgresql

    class RecoverySession(SequenceSession):
        async def execute(self, statement):
            sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            assert "FOR UPDATE OF master_schedule_reminders SKIP LOCKED" in sql
            assert "LIMIT 100" in sql
            assert sql.count(".state = 'accepted'") == 2
            assert ".body" not in sql and ".destination" not in sql
            assert "UPDATE master_schedule_reminders" in sql
            return ScalarResult([MasterScheduleReminder(id=1)])

    session = RecoverySession([])
    await MasterScheduleReminderService()._reconcile_accepted(session)
    assert session.commits == 1


def test_schedule_windows_cover_end_and_beginning_of_month() -> None:
    metadata = campaign().metadata_json

    assert MasterScheduleReminderService.initial_target_month(
        datetime(2026, 8, 28, 9, 59, tzinfo=KYIV_TZ), metadata
    ) is None
    assert MasterScheduleReminderService.initial_target_month(
        datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ), metadata
    ) == date(2026, 9, 1)
    assert MasterScheduleReminderService.follow_up_target_month(
        datetime(2026, 9, 1, 10, 0, tzinfo=KYIV_TZ), metadata
    ) == date(2026, 9, 1)
    assert MasterScheduleReminderService.follow_up_target_month(
        datetime(2026, 9, 4, 0, 0, tzinfo=KYIV_TZ), metadata
    ) is None


def test_coverage_uses_open_minutes_and_subtracts_overlapping_blocks() -> None:
    windows = [MasterAvailabilityWindow(master_id=11, start_at=at(1, 8), end_at=at(1, 20))]
    blocks = [
        MasterTimeBlock(master_id=11, start_at=at(1, 12), end_at=at(1, 14)),
        MasterTimeBlock(master_id=11, start_at=at(1, 13), end_at=at(1, 15)),
    ]

    minutes, coverage = MasterScheduleReminderService.coverage_percent(date(2026, 9, 1), windows, blocks)

    assert minutes == 7 * 60 + 30
    assert coverage == round(minutes * 100 / MasterScheduleReminderService.month_possible_minutes(date(2026, 9, 1)), 1)


def test_low_coverage_message_recommends_fifty_percent_and_follow_up_is_explicit() -> None:
    service = MasterScheduleReminderService()

    initial = service.build_message(campaign(), master(), date(2026, 9, 1), 29.9, follow_up=False)
    follow_up = service.build_message(campaign(), master(), date(2026, 9, 1), 35.0, follow_up=True)

    assert "Олег Коваль" in initial
    assert "вересень" in initial
    assert "хоча б до 50%" in initial
    assert "хоча б до 50%" not in follow_up
    assert follow_up.startswith("Повторне нагадування.")


@pytest.mark.anyio
async def test_delivery_never_falls_back_from_telegram_to_sms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    telegram = RecordingTelegram(fail=True)

    with pytest.raises(RuntimeError, match="telegram unavailable"):
        await MasterScheduleReminderService(telegram).deliver(campaign(), master(), "Нагадування",
            session=SequenceSession([]), key="master-schedule:7:11:2026-09-01:initial")


@pytest.mark.anyio
async def test_initial_scheduler_delivery_records_snapshot(monkeypatch: pytest.MonkeyPatch, no_recovery) -> None:
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    telegram = RecordingTelegram()
    session = SequenceSession(
        [
            [campaign()],
            [master()],
            [],
            [MasterAvailabilityWindow(master_id=11, start_at=at(1, 8), end_at=at(1, 20))],
            [],
        ]
    )

    sent = await MasterScheduleReminderService(telegram).process_due(
        session,
        now=datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ),
    )

    reminder = session.added[0]
    assert sent == 1
    assert isinstance(reminder, MasterScheduleReminder)
    assert reminder.target_month == date(2026, 9, 1)
    assert reminder.initial_open_minutes == 10 * 60 + 30
    assert reminder.initial_channel == MessageChannel.telegram
    assert reminder.initial_sent_at == datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ)
    assert "хоча б до 50%" in telegram.sent[0][1]
    assert session.commits == 4


@pytest.mark.anyio
async def test_follow_up_is_skipped_after_master_increases_availability(monkeypatch: pytest.MonkeyPatch, no_recovery) -> None:
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    reminder = MasterScheduleReminder(
        campaign_id=7,
        master_id=11,
        calendar_master_id=11,
        target_month=date(2026, 9, 1),
        initial_open_minutes=12 * 60,
        initial_attempts=1,
        initial_sent_at=datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ),
        follow_up_attempts=0,
    )
    telegram = RecordingTelegram()
    session = SequenceSession(
        [
            [campaign()],
            [master()],
            [reminder],
            [
                MasterAvailabilityWindow(master_id=11, start_at=at(1, 8), end_at=at(1, 20)),
                MasterAvailabilityWindow(master_id=11, start_at=at(2, 8), end_at=at(2, 20)),
            ],
            [],
        ]
    )

    sent = await MasterScheduleReminderService(telegram).process_due(
        session,
        now=datetime(2026, 9, 1, 10, 0, tzinfo=KYIV_TZ),
    )

    assert sent == 0
    assert reminder.follow_up_skip_reason == "availability_increased"
    assert telegram.sent == []
    assert session.commits == 2


@pytest.mark.anyio
async def test_follow_up_is_repeated_when_master_did_not_increase_availability(monkeypatch: pytest.MonkeyPatch, no_recovery) -> None:
    monkeypatch.setattr(settings, "telegram_bot_token", "token")
    reminder = MasterScheduleReminder(
        campaign_id=7,
        master_id=11,
        calendar_master_id=11,
        target_month=date(2026, 9, 1),
        initial_open_minutes=12 * 60,
        initial_attempts=1,
        initial_sent_at=datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ),
        follow_up_attempts=0,
    )
    telegram = RecordingTelegram()
    session = SequenceSession(
        [
            [campaign()],
            [master()],
            [reminder],
            [MasterAvailabilityWindow(master_id=11, start_at=at(1, 8), end_at=at(1, 20))],
            [],
        ]
    )

    sent = await MasterScheduleReminderService(telegram).process_due(
        session,
        now=datetime(2026, 9, 1, 10, 0, tzinfo=KYIV_TZ),
    )

    assert sent == 1
    assert reminder.follow_up_sent_at == datetime(2026, 9, 1, 10, 0, tzinfo=KYIV_TZ)
    assert reminder.follow_up_attempts == 1
    assert telegram.sent[0][1].startswith("Повторне нагадування.")


@pytest.mark.anyio
async def test_accepted_between_recovery_and_dispatch_does_not_count_as_new_attempt(no_recovery):
    telegram = RecordingTelegram()
    row = MasterScheduleReminder(id=1, campaign_id=campaign().id, master_id=11,
        target_month=date(2026, 9, 1), initial_attempts=1)
    session = SequenceSession([[campaign()], [master()], [row]])

    async def accepted(model, key):
        assert model is TelegramDeliveryAttempt
        return TelegramDeliveryAttempt(key=key, state="accepted", started_at=at(1, 10),
                                       provider_message_id="existing")

    session.get = accepted
    assert await MasterScheduleReminderService(telegram).process_due(
        session, now=datetime(2026, 8, 28, 10, 0, tzinfo=KYIV_TZ),
    ) == 0
    assert row.initial_attempts == 1 and row.initial_provider_message_id == "existing"
    assert not telegram.sent
