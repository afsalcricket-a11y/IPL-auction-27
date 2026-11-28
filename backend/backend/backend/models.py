from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class RtmRequest(BaseModel):
    action: Literal["raise", "respond"]
    amt: Optional[float] = Field(default=None, gt=0)
    m: Optional[bool] = None


class ControlRequest(BaseModel):
    act: Literal["start", "pause", "resume", "skip", "end"]
    p: Optional[Any] = None


def next_bid_increment(current_bid: float) -> float:
    if current_bid < 1.0:
        return 0.05
    if current_bid < 2.0:
        return 0.10
    if current_bid < 5.0:
        return 0.20
    return 0.25
  
