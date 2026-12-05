"""Input contract for 冰场养护热负荷排程."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-rink-thermal'
TITLE = '冰场养护热负荷排程'
METHOD = '季节指数平滑'
TEAM = '芦原体育中心制冰组'
WORKFLOW = '按固定时间窗口记录每次补冰热负荷，用日内周期和趋势估计未来工作窗口。'
DOWNSTREAM = '向制冰班输出预测和留出误差，供班次间隔安排。'
RESOURCE = 'resurface-loads'
SAMPLE_FILE = 'rink-bay2-48h.csv'
MIN_ROWS = 48


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    slot: int = Field(ge=0, le=5000)
    load_kwh: float = Field(ge=0, le=400)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    horizon: int = Field(6, ge=1, le=12)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    rows.sort(key=lambda row: row["slot"])
    intervals = [right["slot"] - left["slot"] for left, right in zip(rows, rows[1:])]
    if any(interval != 1 for interval in intervals):
        raise ValueError("Slots must form a gap-free series with one observation per slot.")
    return rows
