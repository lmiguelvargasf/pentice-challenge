from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from .bookings import Code, Guest, ReservationId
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


class Inboxes(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: dict[Guest, dict[ReservationId, Confirmation]] = Field(
        default_factory=dict
    )

    def accept(self, guest: str, message: Confirmation) -> bool:
        inbox = self.messages.setdefault(guest, {})
        # The inbox entry itself is the durable deduplication marker.
        stored = inbox.get(message.reservation_id)
        if stored is not None:
            if stored != message:
                return False
            log_event("duplicate_suppressed", message.reservation_id)
            return True
        inbox[message.reservation_id] = message
        return True


class DeviceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guest: Guest
    online: bool = True
    drop_acks: int = Field(default=0, alias="dropAcks", ge=0)


class SimulatedGuests:
    def __init__(self, inboxes: JsonFile[Inboxes]):
        self.inboxes = inboxes
        self.settings: dict[str, DeviceSettings] = {}

    async def receive(self, guest: str, message: Confirmation) -> Ack | None:
        device = self.settings.get(guest)
        if device and not device.online:
            return None

        accepted = await self.inboxes.update(lambda data: data.accept(guest, message))
        if not accepted:
            return None
        if device and device.drop_acks:
            device.drop_acks -= 1
            return None
        # A retry after a lost ACK must return another ACK, even for a duplicate.
        return Ack(message.reservation_id)
