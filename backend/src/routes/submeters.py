from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.enums import Role
from src.principal import current_user, require
from src.schemas.submeters import (
    CloseResult,
    ReadingInput,
    ReadingItem,
    Restoration,
    SheetDetail,
    SheetInput,
    SheetList,
    StreamInput,
    StreamItem,
)
from src.services import submeters as service


router = APIRouter(prefix="/submeters", tags=["Submeter restoration and shift closing"])


@router.get("", response_model=list[StreamItem])
def list_streams(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return service.list_streams(limit, offset)


@router.post("", response_model=StreamItem, status_code=201)
def create_stream(data: StreamInput, user=Depends(require(Role.ANALYST, Role.REVIEWER))):
    return service.create_stream(data, user["id"])


@router.put("/{stream_id}/readings", response_model=ReadingItem)
def put_reading(stream_id: UUID, data: ReadingInput, user=Depends(require(Role.ANALYST, Role.REVIEWER))):
    """Add a late reading or correct an existing one (matched by ``reading_id``)."""
    return service.put_reading(stream_id, data, user["id"])


@router.delete("/{stream_id}/readings/{reading_id}", status_code=204)
def delete_reading(stream_id: UUID, reading_id: str, user=Depends(require(Role.ANALYST, Role.REVIEWER))):
    """Withdraw a reading recorded in error; remaining windows are recomputed."""
    return service.delete_reading(stream_id, reading_id, user["id"])


@router.get("/{stream_id}/restoration", response_model=Restoration)
def restoration(stream_id: UUID, _user=Depends(current_user)):
    return service.restoration(stream_id)


@router.get("/{stream_id}/sheets", response_model=SheetList)
def list_sheets(stream_id: UUID, _user=Depends(current_user)):
    return service.list_sheets(stream_id)


@router.post("/{stream_id}/sheets", response_model=SheetDetail, status_code=201)
def open_sheet(stream_id: UUID, data: SheetInput, user=Depends(require(Role.ANALYST, Role.REVIEWER))):
    return service.open_sheet(stream_id, data, user["id"])


@router.post("/{stream_id}/sheets/{sheet_id}/close", response_model=CloseResult)
def close_sheet(stream_id: UUID, sheet_id: UUID, user=Depends(require(Role.REVIEWER))):
    """A duty officer closes the current sheet from the restoration."""
    return service.close_sheet(stream_id, sheet_id, user["id"])
