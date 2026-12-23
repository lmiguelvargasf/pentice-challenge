from dataclasses import dataclass
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .bookings import (
    Bookings,
    Channel,
    Code,
    Contact,
    Guest,
    Recipient,
    Record,
    ReservationId,
)
from .checklist import Checklist
from .events import log_event
from .storage import JsonFile


class Confirmation(BaseModel):
    reservation_id: ReservationId = Field(alias="reservationId")
    confirmation_code: Code = Field(alias="confirmationCode")
    checklist: Checklist | None = None


@dataclass(frozen=True)
class Ack:
    reservation_id: str
    contact_version: int = 0


class ContactChanged(Exception):
    """An in-flight delivery no longer targets the booking's current contact."""


class Receipt(BaseModel):
    recipient: Recipient
    message: Confirmation

    def current_record(self, bookings: Bookings) -> Record | None:
        record = bookings.by_code.get(self.message.confirmation_code)
        if (
            record is None
            or record.booking.reservation_id != self.message.reservation_id
            or record.recipient != self.recipient
        ):
            return None
        return record

    def visible_to(
        self, bookings: Bookings, guest: str, channel: Channel | None = None
    ) -> Record | None:
        # Hide the old receipt as soon as the booking changes, even if the
        # new contact is offline or the server restarts before the next send.
        if self.recipient.guest != guest or (
            channel and self.recipient.channel != channel
        ):
            return None
        return self.current_record(bookings)


class LegacyInboxes(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: dict[Guest, dict[ReservationId, Confirmation]]


class Inboxes(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by_reservation: dict[ReservationId, Receipt] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def read_legacy_inboxes(cls, data: Any) -> Any:
        if not isinstance(data, dict) or "messages" not in data:
            return data
        receipts = {}
        for guest, messages in LegacyInboxes.model_validate(data).messages.items():
            recipient = Recipient(guest, Contact(guest=guest).delivery_channel)
            for reservation_id, message in messages.items():
                if reservation_id in receipts:
                    raise ValueError("Conflicting inbox entries")
                receipts[reservation_id] = Receipt(recipient=recipient, message=message)
        return {"by_reservation": receipts}

    @model_validator(mode="after")
    def validate_reservation_keys(self) -> Self:
        for key, receipt in self.by_reservation.items():
            if key != receipt.message.reservation_id:
                raise ValueError("Inbox key does not match the message reservation")
        return self

    def accept(self, receipt: Receipt, bookings: Bookings) -> bool:
        if receipt.current_record(bookings) is None:
            raise ContactChanged
        reservation_id = receipt.message.reservation_id
        stored = self.by_reservation.get(reservation_id)
        if stored is None:
            self.by_reservation[reservation_id] = receipt
        elif stored == receipt:
            log_event("duplicate_suppressed", reservation_id)
        elif (
            stored.message == receipt.message
            and stored.recipient.version < receipt.recipient.version
        ):
            # Move the existing confirmation, including after a lost ACK.
            stored.recipient = receipt.recipient
        else:
            return False
        return True


class DeviceSettings(Contact):
    online: bool = True
    drop_acks: int = Field(default=0, alias="dropAcks", ge=0)


class SimulatedGuests:
    def __init__(self, inboxes: JsonFile[Inboxes], bookings: JsonFile[Bookings]):
        self.inboxes = inboxes
        self.bookings = bookings
        self.settings: dict[str, DeviceSettings] = {}

    async def receive(self, recipient: Recipient, message: Confirmation) -> Ack | None:
        device = self.settings.get(recipient.guest)
        if device and not device.online:
            return None

        # A contact edit and a simulated delivery have a definite commit order.
        receipt = Receipt(recipient=recipient, message=message)
        accepted = await self.inboxes.update_with(
            self.bookings, lambda inboxes, current: inboxes.accept(receipt, current)
        )
        if not accepted:
            return None
        if device and device.drop_acks:
            device.drop_acks -= 1
            return None
        # A retry after a lost ACK must return another ACK, even for a duplicate.
        return Ack(message.reservation_id, recipient.version)
