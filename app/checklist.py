from enum import StrEnum
from typing import Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)


class PreArrival(BaseModel):
    """Synthetic stay details supplied by the caller for one booking."""

    model_config = ConfigDict(extra="forbid")

    check_in_at: AwareDatetime = Field(alias="checkInAt")
    check_out_at: AwareDatetime = Field(alias="checkOutAt")
    due_at: AwareDatetime = Field(alias="dueAt")
    host_contact: str = Field(
        alias="hostContact",
        pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$",
        description="Simulated host chat alias",
    )

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if not self.due_at <= self.check_in_at < self.check_out_at:
            raise ValueError("Expected dueAt <= checkInAt < checkOutAt")
        return self


class Item(StrEnum):
    CHECK_IN = "checkIn"
    ID = "idReminder"
    DEPOSIT = "depositReminder"
    HOST = "hostContact"


class Checklist(BaseModel):
    """The delivered instructions stay unchanged when the guest marks items."""

    details: PreArrival
    reminders: dict[Item, str] = {
        Item.CHECK_IN: "Review the check-in and check-out times for this stay.",
        Item.ID: "Check whether this stay requires ID verification.",
        Item.DEPOSIT: "Check whether a deposit hold requires your approval.",
        Item.HOST: "Find the host chat alias for questions about arrival.",
    }


class ItemReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed: StrictBool = Field(description="Simulated guest self-report only")


class Progress(BaseModel):
    reservation_id: str = Field(alias="reservationId")
    due_at: AwareDatetime = Field(alias="dueAt")
    delivery_acknowledged: bool = Field(alias="deliveryAcknowledged")
    self_reported: list[Item] = Field(alias="selfReported")
    outstanding: list[Item]
    overdue: bool
