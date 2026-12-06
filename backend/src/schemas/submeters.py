from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StreamInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    run_id: UUID
    window_start: int = Field(ge=0, le=100000)
    window_end: int = Field(ge=0, le=100000)

    @model_validator(mode="after")
    def ordered(self):
        if self.window_start > self.window_end:
            raise ValueError("window_start must not exceed window_end")
        return self


class StreamItem(BaseModel):
    id: UUID
    name: str
    run_id: UUID
    window_start: int
    window_end: int
    created_at: datetime


class ReadingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reading_id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    start_slot: int = Field(ge=0, le=100000)
    end_slot: int = Field(ge=0, le=100000)
    total_kwh: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if self.start_slot > self.end_slot:
            raise ValueError("start_slot must not exceed end_slot")
        return self


class ReadingItem(BaseModel):
    id: UUID
    reading_id: str
    start_slot: int
    end_slot: int
    total_kwh: float
    updated_at: datetime


class SheetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window_start: int = Field(ge=0, le=100000)
    window_end: int = Field(ge=0, le=100000)

    @model_validator(mode="after")
    def ordered(self):
        if self.window_start > self.window_end:
            raise ValueError("window_start must not exceed window_end")
        return self


class RestoredWindow(BaseModel):
    slot: int
    forecast_kwh: float
    restored_kwh: float


class Segment(BaseModel):
    reading_id: str
    start_slot: int
    end_slot: int
    total_kwh: float
    restored_kwh: float
    residual_kwh: float
    balanced: bool


class ReadingRef(BaseModel):
    reading_id: str
    start_slot: int
    end_slot: int
    total_kwh: float


class Conflict(BaseModel):
    reason: str
    window_start: int
    window_end: int
    readings: list[ReadingRef]


class CarryEntry(BaseModel):
    source_sheet_id: UUID
    slot: int
    amount_kwh: float
    locked_kwh: float
    restored_kwh: float


class Restoration(BaseModel):
    stream_id: UUID
    name: str
    run_id: UUID
    window_start: int
    window_end: int
    forecast_windows: int
    status: Literal["balanced", "conflict"]
    window_lower_kwh: float
    window_upper_kwh: float
    objective_sq_error: float
    window_total_kwh: float
    windows: list[RestoredWindow]
    segments: list[Segment]
    conflicts: list[Conflict]
    carry_pending: list[CarryEntry]


class SheetItem(BaseModel):
    id: UUID
    stream_id: UUID
    window_start: int
    window_end: int
    state: Literal["open", "closed"]
    settlement_kwh: float | None
    created_at: datetime
    closed_at: datetime | None


class SheetDetail(SheetItem):
    locked_windows: list[RestoredWindow]
    carry: list[CarryEntry]
    pending_carry: list[CarryEntry]


class CloseResult(BaseModel):
    sheet: SheetDetail
    status: Literal["closed"]
    balanced_segments: int
    window_total_kwh: float


class SheetList(BaseModel):
    stream_id: UUID
    sheets: list[SheetDetail]
