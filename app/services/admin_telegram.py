"""Private opt-in for operations staff. No dependence on Telegram contacts or master chat IDs."""
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
import hmac
import re
import secrets

from sqlalchemy import select, text

from app.core.config import settings
from app.models.order import Order
from app.models.shop_notice import ShopLink
from app.services.messaging import TelegramMessageProvider
from app.services.telegram_delivery import (
    TelegramDeliveryConflict, TelegramDeliveryUncertain, TelegramDestinationUnavailable,
    TelegramRejected, durable_telegram_send,
)
from app.services.telegram_inbox import commit_event_business_action


def enabled():
    return bool(settings.admin_telegram_orders_enabled and settings.shop_notices_enabled
                and settings.telegram_bot_token and (settings.telegram_webhook_secret or "").strip()
                and re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", settings.telegram_bot_username or ""))


def digest(purpose, value):
    return hmac.digest(settings.secret_key.encode(), f"admin-tg:{purpose}:{value}".encode(), "sha256")


# Mirrors require_order_access == operations. The displayed role is not an authorization source.
ACCESS = """a.is_active AND a.security_locked_at IS NULL AND
    (a.is_superuser OR ((a.can_record_sales OR a.can_manage_shipments OR
    a.can_fiscalize_sales OR a.can_fiscalize_returns) AND NOT EXISTS
    (SELECT 1 FROM masters m WHERE m.admin_user_id=a.id)))"""


async def eligible(session, uid):
    return bool(await session.scalar(text(f"SELECT {ACCESS} FROM admin_users a WHERE a.id=:uid"), {"uid": uid}))


async def redeem(session, token, update):
    # Consume before contacting Telegram. A lost code requires an explicit fresh link.
    done = {"ok": True, "handled": True, "action": "admin_connect"}
    message = update.get("message")
    if not enabled() or not isinstance(message, dict) or not re.fullmatch(r"a_[\w-]{32}", token, re.ASCII):
        return done
    sender, chat = message.get("from"), message.get("chat")
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return done
    cid = chat.get("id")
    if (type(cid) is not int or not 0 < cid < 2**63 or chat.get("type") != "private"
            or type(sender.get("id")) is not int or sender["id"] != cid or sender.get("is_bot") is not False
            or message.get("forward_origin") or message.get("via_bot")):
        return done
    code = f"{secrets.randbelow(10**8):08d}"
    matched = await session.scalar(text(f"""UPDATE admin_telegram t SET nonce=NULL, candidate=:chat,
        challenge=:proof FROM admin_users a WHERE a.id=t.admin_id AND {ACCESS}
        AND t.issued_version=a.session_version AND t.chat IS NULL AND t.nonce=:nonce AND t.expires_at>now() RETURNING t.admin_id"""),
        dict(chat=cid, proof=digest("challenge", code), nonce=digest("start", token)))
    if matched:
        await commit_event_business_action(session, done)
        try:
            # Never put the proof in the persistent Telegram reply ledger.
            await TelegramMessageProvider().send_message(destination=str(cid), body=(
                f"Soul Cuts · Підключення адміністратора. Код {code}. "
                "Введіть його лише у своєму Backoffice. Нікому не передавайте."))
        except Exception:
            # No blind retry of a private one-time challenge.
            return done
    return done


async def enqueue(session, event_id, oid):
    if not enabled():
        return
    amount = await session.scalar(select(Order.total_amount).join(ShopLink, ShopLink.order_id == Order.id).where(
        Order.id == oid, Order.channel == "shop", ~Order.simulation))
    if amount is None:
        return
    recipients = defaultdict(dict)
    for row in await session.execute(text(f"""SELECT t.admin_id, t.chat, t.generation, a.session_version
        FROM admin_telegram t JOIN admin_users a ON a.id=t.admin_id
        WHERE t.new_orders AND t.chat IS NOT NULL AND {ACCESS}""")):
        recipients[row.chat][str(row.admin_id)] = [str(row.generation), row.session_version]
    if recipients:
        body = (f"🛒 Нове замовлення #{oid} · {amount:.2f} грн\n"
                f"https://admin.soulcuts.com.ua/orders/{oid}")
        await session.execute(text("""INSERT INTO admin_telegram_orders(event_id, chat, recipients, body)
            VALUES (:event, :chat, CAST(:snapshot AS jsonb), :body)
            ON CONFLICT(event_id, chat) DO NOTHING"""), [
                dict(event=event_id, chat=chat, snapshot=json.dumps(snapshot), body=body)
                for chat, snapshot in recipients.items()])


async def authorized(session, job):
    if not enabled():
        return False
    rows = await session.execute(text(f"""SELECT t.admin_id, t.generation, a.session_version
        FROM admin_telegram t JOIN admin_users a ON a.id=t.admin_id
        WHERE t.chat=:chat AND t.new_orders AND {ACCESS}
        AND EXISTS (SELECT 1 FROM admin_attention e JOIN orders o ON o.id=e.entity_id
          WHERE e.id=:event AND e.kind='order_created' AND o.channel='shop' AND NOT o.simulation)
        FOR SHARE OF t,a"""), dict(chat=job.chat, event=job.event_id))
    return any(job.recipients.get(str(r.admin_id)) == [str(r.generation), r.session_version] for r in rows)


class StaleSubscription(TelegramRejected):
    pass


async def tick(session):
    job = (await session.execute(text("""UPDATE admin_telegram_orders SET
        attempts=attempts+1, state='sending', due=now()+interval '2 minutes'
        WHERE id=(SELECT id FROM admin_telegram_orders WHERE state IN ('pending','sending')
            AND due<=now() ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *"""))).first()
    if not job:
        return False

    class GuardedTransport:
        async def send_message(self, *, destination, body):
            # durable_telegram_send commits ownership before calling the provider.
            if destination != str(job.chat) or not await authorized(session, job):
                raise StaleSubscription("Subscription unavailable")
            return await TelegramMessageProvider().send_message(destination=destination, body=body)

    state, delay = "cancelled", 0
    if job.created_at > datetime.now(UTC)-timedelta(hours=1) and await authorized(session, job):
        try:
            await durable_telegram_send(session, GuardedTransport(), key=f"admin-order:{job.id}",
                destination=str(job.chat), body=job.body, enforce_payload_identity=True)
            state = "accepted"
        except StaleSubscription:
            state = "cancelled"
        except (TelegramDeliveryConflict, TelegramDestinationUnavailable):
            state = "failed"
        except TelegramRejected:
            state = "pending" if job.attempts < 3 else "failed"
            delay = 60 * job.attempts
        except TelegramDeliveryUncertain:
            state = "uncertain"
    await session.execute(text("""UPDATE admin_telegram_orders SET state=:state, due=:due
        WHERE id=:id AND attempts=:attempt"""), dict(id=job.id, state=state, attempt=job.attempts,
        due=datetime.now(UTC)+timedelta(seconds=delay)))
    await session.commit()
    return True
