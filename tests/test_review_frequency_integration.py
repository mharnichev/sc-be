"""Review discovery with real PostgreSQL savepoints and no external delivery."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

from app.models.messaging import (
    Campaign, CampaignStatus, CampaignType, ClientCommunicationPreference, ConsentStatus,
    MessageChannel, MessagePurpose, MessageTemplate, ReviewRequest, ReviewRequestStatus,
)
from app.services.messaging import KYIV_TZ, MessagingService
from test_segments_integration import (
    SandboxProvider, add_booking, add_customer, anyio_backend, database,  # noqa: F401
)


@pytest.mark.anyio
@pytest.mark.parametrize("unanswered,submitted", [(7, 30), (0, 30), (0, 0)])
async def test_review_discovery_batches_history_and_tracks_new_requests(database, unanswered, submitted):
    now = datetime.now(KYIV_TZ)
    service = MessagingService(providers={MessageChannel.sms: SandboxProvider()})
    async with database() as session:
        template = MessageTemplate(name="Synthetic", channel=MessageChannel.sms, body="Review {{review_link}}")
        session.add(template)
        await session.flush()
        session.add(Campaign(
            name="Synthetic reviews", type=CampaignType.post_visit_review_request,
            status=CampaignStatus.active, channel=MessageChannel.sms, purpose=MessagePurpose.review_request,
            template_id=template.id, metadata_json={
                "primary_channel": "sms", "frequency_cap_days": unanswered,
                "submitted_frequency_cap_days": submitted,
            },
        ))
        customers = [await add_customer(session, i) for i in range(3)]
        for customer in customers:
            session.add(ClientCommunicationPreference(
                customer_id=customer.id, marketing_consent=ConsentStatus.opted_in,
            ))
            for minutes in (90, 30):
                visit = await add_booking(session, customer, now - timedelta(minutes=minutes))
                visit.completed_at = visit.end_at
        await session.commit()

        history_queries = []

        def count_history(conn, cursor, statement, parameters, context, executemany):
            if "FROM review_requests" in statement and "WHERE review_requests.customer_id" in statement:
                history_queries.append(statement)

        event.listen(session.get_bind(), "before_cursor_execute", count_history)
        try:
            expected = 3 if unanswered else 6
            assert await service.create_review_requests_for_completed_appointments(session) == expected
            assert len(history_queries) == int(bool(unanswered or submitted))
        finally:
            event.remove(session.get_bind(), "before_cursor_execute", count_history)

        if unanswered:
            requests = (await session.scalars(select(ReviewRequest).order_by(ReviewRequest.customer_id))).all()
            assert [item.customer_id for item in requests] == [customer.id for customer in customers]
            requests[0].status = ReviewRequestStatus.failed
            requests[1].status = ReviewRequestStatus.submitted
            requests[1].created_at = now - timedelta(days=60)
            requests[1].reviewed_at = now - timedelta(days=15)
            await session.commit()
            assert await service.create_review_requests_for_completed_appointments(session) == 1
            scheduled = await session.scalars(
                select(ReviewRequest.customer_id).where(ReviewRequest.status == ReviewRequestStatus.scheduled)
            )
            assert sorted(scheduled) == [customers[0].id, customers[2].id]
