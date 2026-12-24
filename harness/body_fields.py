"""Limits for the lists and unknown keys of a request body.

A body model gives each list a greatest length, and each object that refuses unknown keys a greatest number of them, so
a 422 stays short and the OpenAPI document states the limits.

- `BodyList[T]` for a list: at most LIST_ITEMS items, `maxItems` in the OpenAPI document. A list over its limit gets
  one `too_long` error for the list. A list whose items can get many errors each takes a lower limit of its own
  (`tools`): each tool has several fields to report.
- `ClosedBody` for an object that refuses unknown keys: one with more keys than its number of fields plus UNKNOWN_KEYS
  gets one `too_long` error, before any key is looked at.

Within the limits every wrong item and unknown key is reported.

Pydantic's `max_length` stops early for lists only: it validates at most one item past the limit. On a typed map
(`dict[str, int]`) every value is validated first, so it does not limit the errors there: use a list or a `ClosedBody`.
A bare `dict` builds no errors for its keys and values. Free-form objects (`metadata`, a tool's `parameters`, a
runner's `info` or result) are bare and need no limit here.
tests/test_request_body_lists.py checks every route's body, and fails on a shape it cannot bound.
"""
from __future__ import annotations

from typing import Annotated, Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import PydanticKnownError

LIST_ITEMS = 1000
UNKNOWN_KEYS = 32

T = TypeVar("T")
BodyList = Annotated[list[T], Field(max_length=LIST_ITEMS)]


class ClosedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _limit_unknown_keys(cls, data: Any) -> Any:
        most = len(cls.model_fields) + UNKNOWN_KEYS
        if isinstance(data, dict) and len(data) > most:
            raise PydanticKnownError("too_long", {"field_type": "Object", "max_length": most,
                                                  "actual_length": len(data)})
        return data
