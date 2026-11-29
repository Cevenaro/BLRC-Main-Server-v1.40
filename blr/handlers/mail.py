"""In-game mail (PWAPICommon v1.100 / BLR.exe v1.40 `0x00CFCAB0` & `0x00CFC6F0`).

BLR.exe v1.40 parses `<ArrayOfPWMailItem><PWMailItem UID RID SID SN TS XD RD SB MS GP MD /></ArrayOfPWMailItem>`:
- `XD` (`ExpirationDate` = `TS + 30 days`) MUST be present or `FoxMailMetaData::ParseFromXML` (`0x00CAB7A0` ->
  `0x00CFCAB0`) leaves `ExpirationDate = 0`, marking every mail `Expired` in red and blocking extraction.
- `MD` (`MailData`, parsed by `0x00CFC6F0`) carries item attachments as XML-escaped
  `<ArrayOfPWMailAttachmentItem><PWMailAttachmentItem AT="1" GID="<StoreGuid>" ID="<UnlockID>" PTD="<Dur>" USE="1" />...</ArrayOfPWMailAttachmentItem>`
  (or `<Root />` when empty / already claimed).
- `MailCreate` (`68`) reply parser (`0x00BD6170`) requires exact 3-byte `T:0` (`EMSE_OK`) or `F:<1..4>`.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from ..net.tcp import Connection
from ..protocol import Message, MessageType, compress
from ..storage.base import InventoryItem, Mail, Transaction, utcnow
from .base import Context
from .game import _user_id, on_item
from .inventory import (
    DAYS,
    EMPTY_GUID,
    HELD_CATEGORIES,
    NEVER,
    PERMANENT,
    TransactionType,
    _date,
    _owned_item,
    inventory_update,
    store_guid,
)
from .player import push_funds

ATTACHMENT_NAMESPACE = uuid.UUID("6f1c5d2e-3b7a-4c1e-9a55-b1a140000002")
SLOTS = "ABCD"
MAIL_EXPIRY_DAYS = 30


class MailSendResult:
    """Engine.OnlineSubsystemTypes.EMailSendResult (`0x00BD6170`)."""
    OK = 0
    InsufficientFunds = 1
    InvalidItem = 2
    MissingItem = 3
    InvalidRecipient = 4


def _xml_attr(value: object) -> str:
    text = str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _attachment_guid(mail: Mail, slot: int) -> str:
    if mail.received or slot >= len(mail.items) or mail.items[slot] < 0:
        return EMPTY_GUID
    return str(uuid.uuid5(ATTACHMENT_NAMESPACE, f"{mail.mail_id}:{slot}"))


def _mail_data_xml(mail: Mail) -> str:
    if mail.received:
        return "<Root />"
    dur = mail.duration if 0 <= mail.duration <= PERMANENT else PERMANENT
    rows = [
        f'<PWMailAttachmentItem AT="1" GID="{store_guid(item_id)}" ID="{item_id}" PTD="{dur}" USE="1" />'
        for item_id in mail.items
        if item_id >= 0
    ]
    if not rows:
        return "<Root />"
    return f"<ArrayOfPWMailAttachmentItem>{''.join(rows)}</ArrayOfPWMailAttachmentItem>"


def mail_xml(mails: list[Mail]) -> str:
    rows = []
    for m in mails:
        items = (-1, -1, -1, -1) if m.received else m.items
        gp = 0 if m.received else m.gp
        zp = 0 if m.received else m.zp
        expires_at = m.sent + timedelta(days=MAIL_EXPIRY_DAYS)
        attrs: dict[str, object] = {
            "UID": m.mail_id,
            "RID": m.recipient_id,
            "SID": m.sender_id,
            "SN": m.sender_name,
            "TS": _date(m.sent),
            "XD": _date(expires_at),
            "RD": "true" if m.read else "false",
            "SB": m.subject,
            "MS": m.message,
            "MD": _mail_data_xml(m),
            "GP": gp,
            "ZP": zp,
            "DR": m.duration,
        }
        attrs |= {f"I{s}": _attachment_guid(m, i) for i, s in enumerate(SLOTS)}
        attrs |= {f"I{s}U": items[i] for i, s in enumerate(SLOTS)}
        rows.append("<PWMailItem " + " ".join(f'{k}="{_xml_attr(v)}"' for k, v in attrs.items()) + " />")
    return f'<?xml version="1.0"?><ArrayOfPWMailItem>{"".join(rows)}</ArrayOfPWMailItem>'


async def notify(ctx: Context, mail: Mail) -> bool:
    """Pushes MailNotification (80, `T:<ArrayOfPWMailItem>`) for a stored mail to the recipient if online."""
    session = ctx.sessions.get(mail.recipient_id)
    if session is None:
        return False
    return await session.push("Item", MessageType.MailNotification, compress(f"T:{mail_xml([mail])}".encode()))


async def _find(ctx: Context, user_id: int, mail_id: str) -> Mail | None:
    return next((m for m in await ctx.storage.list_mail(user_id) if m.mail_id.lower() == mail_id.lower()), None)


@on_item(MessageType.MailQueryUser)
async def query_mail(ctx: Context, conn: Connection, message: Message) -> bytes:
    """PWMailQueryUserReq: userId. Parser 0xBD1D40 -> 0xCAB7A0 -> 0xCFCAB0: T: then ArrayOfPWMailItem XML."""
    return compress(f"T:{mail_xml(await ctx.storage.list_mail(_user_id(conn, message)))}".encode())


@on_item(MessageType.MailCreate)
async def create_mail(ctx: Context, conn: Connection, message: Message) -> str:
    """PWMailCreateReq: sender:recipient(id or name):subjectColons:subject...:messageColons:message...:
    itemA:itemB:itemC:itemD:gp:zp:duration. Reply parser 0xBD6170 requires 3-byte T:0 or F:<EMailSendResult>."""
    f = message.fields
    try:
        sender_id = int(f[0])
        pos = 3
        subject_parts = int(f[2]) + 1
        subject = ":".join(f[pos:pos + subject_parts])
        pos += subject_parts
        message_parts = int(f[pos]) + 1
        body = ":".join(f[pos + 1:pos + 1 + message_parts])
        pos += 1 + message_parts
        guids, (gp, zp, duration) = f[pos:pos + 4], (int(x) for x in f[pos + 4:pos + 7])
    except (ValueError, IndexError):
        conn.log.warning(f"bad mail request: {message.text}")
        return f"F:{MailSendResult.InvalidItem}"

    if f[1].startswith("#") and f[1][1:].isdigit():
        recipient_id = int(f[1][1:])
    elif f[1].isdigit():
        recipient_id = int(f[1])
    else:
        found = await ctx.storage.find_profiles(f[1], exact=True, limit=1)
        if found:
            recipient_id = found[0].user_id
        else:
            acc = await ctx.storage.get_account(f[1])
            recipient_id = acc.user_id if acc is not None else 0
    sender = await ctx.storage.get_profile(sender_id)
    if (
        sender is None
        or recipient_id == sender_id
        or await ctx.storage.get_profile(recipient_id) is None
        or gp < 0
        or zp < 0
    ):
        return f"F:{MailSendResult.InvalidRecipient}"

    real = [g.lower() for g in guids if g and g != EMPTY_GUID]
    if len(set(real)) != len(real):
        conn.log.warning(f"mail refused: the same item is attached twice ({guids})")
        return f"F:{MailSendResult.InvalidItem}"
    items = []
    for guid in guids:
        owned = await _owned_item(ctx, sender_id, guid) if guid and guid != EMPTY_GUID else None
        if guid and guid != EMPTY_GUID and owned is None:
            conn.log.warning(f"mail refused: sender does not own {guid}")
            return f"F:{MailSendResult.MissingItem}"
        items.append(owned)
    attached = [i for i in items if i]
    now = utcnow()
    if any(i.expires <= now for i in attached):
        conn.log.warning("mail refused: an attached rental has expired")
        return f"F:{MailSendResult.InvalidItem}"
    duration = duration if 0 <= duration < len(DAYS) else PERMANENT
    duration = min([duration, *(i.duration for i in attached)])
    mail = Mail(mail_id=str(uuid.uuid4()), recipient_id=recipient_id, sender_id=sender_id,
                sender_name=sender.player_name, subject=subject[:255], message=body,
                items=tuple(i.item_id if i else -1 for i in items), gp=gp, zp=zp, duration=duration)
    receipts = [Transaction(user_id=sender_id, type=TransactionType.Gift, item_id=i.item_id,
                            instance_id=i.instance_id, duration=i.duration, recipient_id=recipient_id)
                for i in attached]
    if not await ctx.storage.send_mail(mail, attached, gp, zp, (ctx.config.starting_gp, ctx.config.starting_zp),
                                       receipts):
        conn.log.warning("mail refused: insufficient funds or an item is already gone")
        return f"F:{MailSendResult.InsufficientFunds}"
    await notify(ctx, mail)
    if gp or zp:
        await push_funds(ctx, sender_id)
    conn.log.info(f"mail from {sender_id} to {recipient_id}: '{subject}' items={mail.items} gp={gp} zp={zp}")
    return f"T:{MailSendResult.OK}"


@on_item(MessageType.MailMarkRead)
async def mark_read(ctx: Context, conn: Connection, message: Message) -> str:
    """PWMailMarkRead: recipientId:mailGuid; reply T|F."""
    f = message.fields
    mail = await _find(ctx, int(f[0]), f[1]) if len(f) > 1 and f[0].isdigit() else None
    if mail is None:
        return "F"
    mail.read = True
    await ctx.storage.save_mail(mail)
    return "T"


@on_item(MessageType.MailDestroy)
async def destroy_mail(ctx: Context, conn: Connection, message: Message) -> str:
    """PWMailDestroyReq: recipientId:mailGuid; reply T|F."""
    f = message.fields
    mail = await _find(ctx, int(f[0]), f[1]) if len(f) > 1 and f[0].isdigit() else None
    if mail is None:
        return "F"
    await ctx.storage.delete_mail(mail.mail_id)
    return "T"


@on_item(MessageType.MailReceiveItems)
async def receive_items(ctx: Context, conn: Connection, message: Message) -> str | None:
    """PWMailOpenReq: userId:mailGuid. Attachments become inventory items, GP/ZP is credited; pushes
    InventoryUpdated & QueryAllFunds first, then replies T so the client's inventory cache is current."""
    f = message.fields
    user_id = int(f[0]) if f and f[0].isdigit() else 0
    mail = await _find(ctx, user_id, f[1]) if len(f) > 1 else None
    if mail is None or mail.received:
        return "F"
    now = utcnow()
    days = DAYS[mail.duration] if 0 <= mail.duration < len(DAYS) else None
    cat_by_id = {c.item_id: c.category for c in await ctx.storage.list_catalog()}
    new_items = []
    for item_id in (i for i in mail.items if i >= 0):
        held = cat_by_id.get(item_id, "") in HELD_CATEGORIES or item_id == 74
        active = not held
        dur = PERMANENT if held else mail.duration
        exp = NEVER if (held or days is None) else now + timedelta(days=days)
        new_items.append(InventoryItem(instance_id=str(uuid.uuid4()), user_id=user_id, item_id=item_id,
                                       store_id=store_guid(item_id), purchase_type=2, duration=dur,
                                       purchased=now, expires=exp,
                                       activated=active, activated_at=now if active else None))
    receipts = [Transaction(user_id=user_id, type=TransactionType.Gift, item_id=i.item_id, instance_id=i.instance_id,
                            duration=i.duration, recipient_id=user_id) for i in new_items]
    if not await ctx.storage.claim_mail(mail.mail_id, user_id, new_items, mail.gp, mail.zp,
                                        (ctx.config.starting_gp, ctx.config.starting_zp), receipts):
        return "F"
    if new_items:
        await conn.send(MessageType.InventoryUpdated, inventory_update(user_id, new_items))
    if mail.gp or mail.zp:
        await push_funds(ctx, user_id)
    conn.log.info(f"mail {mail.mail_id} opened by {user_id}: {len(new_items)} item(s), gp={mail.gp}, zp={mail.zp}")
    await conn.send(MessageType.MailReceiveItems, "T")
    return None
