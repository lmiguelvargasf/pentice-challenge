import re
import secrets
import string
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .checklist import Item, PreArrival, Progress

Code = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]{5}$")]
Guest = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)
]
ReservationId = Annotated[
    str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
]
Channel = Literal["email", "sms"]
PHONE = re.compile(r"\+[1-9][0-9]{1,14}")
EMAIL = re.compile(r"[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+")


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guest: Guest
    channel: Channel | None = None

    @model_validator(mode="after")
    def validate_address(self) -> Self:
        if self.channel == "sms" and not PHONE.fullmatch(self.guest):
            raise ValueError(
                "SMS requires an international number such as +14155550123"
            )
        if self.channel == "email" and not EMAIL.fullmatch(self.guest):
            raise ValueError("Email requires an email address")
        return self

    @property
    def delivery_channel(self) -> Channel:
        # Original bookings also accept opaque simulator aliases such as "sam".
        return self.channel or ("sms" if PHONE.fullmatch(self.guest) else "email")

    def same_destination(self, other: "Contact") -> bool:
        return (
            self.guest == other.guest
            and self.delivery_channel == other.delivery_channel
        )


class ContactUpdate(Contact):
    channel: Channel
    expected_version: int | None = Field(
        default=None, alias="expectedVersion", ge=0, strict=True
    )


@dataclass(frozen=True)
class Recipient:
    guest: Guest
    channel: Channel
    version: int = 0


class Booking(Contact):
    reservation_id: ReservationId = Field(alias="reservationId")
    pre_arrival: PreArrival | None = Field(default=None, alias="preArrival")


class DeliveryStatus(BaseModel):
    attempts: int = 0
    acknowledged: bool = False
    last_attempt_at: AwareDatetime | None = Field(default=None, alias="lastAttemptAt")
    next_attempt_at: AwareDatetime | None = Field(default=None, alias="nextAttemptAt")
    acknowledged_at: AwareDatetime | None = Field(default=None, alias="acknowledgedAt")


class Record(BaseModel):
    booking: Booking
    contact_version: int = 0
    delivery: DeliveryStatus = Field(default_factory=DeliveryStatus)
    reported: set[Item] = Field(default_factory=set)

    @property
    def recipient(self) -> Recipient:
        return Recipient(
            self.booking.guest, self.booking.delivery_channel, self.contact_version
        )

    def change_contact(self, contact: ContactUpdate) -> bool:
        if self.booking.same_destination(contact):
            return False
        if self.delivery.acknowledged:
            raise ReservationConflict("Delivery already acknowledged")
        if (
            contact.expected_version is not None
            and contact.expected_version != self.contact_version
        ):
            raise ReservationConflict("Contact version has changed")

        self.booking = self.booking.model_copy(
            update={"guest": contact.guest, "channel": contact.channel}
        )
        self.contact_version += 1
        self.delivery.next_attempt_at = None
        return True

    def progress(self, now: datetime) -> Progress | None:
        details = self.booking.pre_arrival
        if details is None:
            return None
        outstanding = [item for item in Item if item not in self.reported]
        return Progress(
            reservationId=self.booking.reservation_id,
            dueAt=details.due_at,
            deliveryAcknowledged=self.delivery.acknowledged,
            selfReported=[item for item in Item if item in self.reported],
            outstanding=outstanding,
            overdue=bool(outstanding) and now >= details.due_at,
        )

    @model_validator(mode="before")
    @classmethod
    def read_legacy_deadline(cls, data: Any) -> Any:
        # Older files kept a Unix deadline outside delivery, even after an ACK.
        if isinstance(data, dict) and data.get("next_attempt_at"):
            delivery = data.get("delivery", {})
            if isinstance(delivery, dict) and not delivery.get("acknowledged"):
                return {
                    **data,
                    "delivery": {"nextAttemptAt": data["next_attempt_at"], **delivery},
                }
        return data


class ReservationConflict(Exception):
    pass


class CodeUnavailable(Exception):
    pass


def generate_code() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(5))


class Bookings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by_code: dict[Code, Record] = Field(default_factory=dict)

    def find(self, reservation_id: str) -> Record | None:
        for record in self.by_code.values():
            if record.booking.reservation_id == reservation_id:
                return record
        return None

    def add(self, booking: Booking) -> bool:
        existing = self.find(booking.reservation_id)
        if existing:
            if not existing.booking.same_destination(booking):
                raise ReservationConflict("Reservation has a different contact")
            if existing.booking.pre_arrival != booking.pre_arrival:
                raise ReservationConflict(
                    "Reservation has different pre-arrival details"
                )
            return False

        # Allocation and insertion happen in the same file transaction.
        for _ in range(100):
            code = generate_code()
            if code not in self.by_code:
                self.by_code[code] = Record(booking=booking)
                return True
        raise CodeUnavailable
