"""
Polymarket-specific API response models (Pydantic).
These are parsing DTOs — they map raw API responses to domain types.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class PolymarketToken(BaseModel):
    token_id: str
    outcome: str


class PolymarketMarketRaw(BaseModel):
    condition_id: str = Field(alias="conditionId", default="")
    question_id: str = Field(alias="questionID", default="")
    slug: str = ""
    question: str = ""
    description: str = ""
    end_date_iso: str = Field(alias="endDate", default="")
    neg_risk: bool = Field(alias="negRisk", default=False)
    active: bool = True
    closed: bool = False
    resolved: bool = False
    tokens: list[PolymarketToken] = []

    model_config = {"populate_by_name": True}


class PolymarketOrderBookLevel(BaseModel):
    price: str
    size: str


class PolymarketOrderBook(BaseModel):
    asset_id: str
    bids: list[PolymarketOrderBookLevel] = []
    asks: list[PolymarketOrderBookLevel] = []
    hash: str = ""
    timestamp: str = ""
