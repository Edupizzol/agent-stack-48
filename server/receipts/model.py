"""Receipt model, mirroring contracts/receipt.schema.json, plus ID and hash helpers."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

RECEIPT_ID_PATTERN = r"^rcpt_[0-9a-f]{8}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"

Kind = Literal["source", "derived"]
Source = Literal["usaspending", "portal_transparencia", "bcb_ptax", "sandcovery", "spendproof"]
Method = Literal["GET", "POST", "COMPUTE"]
Unit = Literal["USD", "BRL", "percent", "BRL_per_USD"]
Metric = Literal["obligated", "outlay", "empenhado", "liquidado", "pago"]

# Spending stages per country (contracts/tools.md, "Metrics"); the first is the default.
METRICS: dict[str, tuple[str, ...]] = {
    "US": ("obligated", "outlay"),
    "BR": ("pago", "empenhado", "liquidado"),
}

SOURCE_SOURCES = frozenset({"usaspending", "portal_transparencia", "bcb_ptax"})
DERIVED_SOURCES = frozenset({"sandcovery", "spendproof"})


class Value(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1)
    amount: float
    unit: Unit
    period: str = Field(min_length=1)
    metric: Metric | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        # `metric` is optional in the schema, which has no null for it: omit it when unknown.
        data = handler(self)
        if data.get("metric") is None:
            data.pop("metric", None)
        return data


class Derived(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: list[str] = Field(min_length=1)
    code: str = Field(min_length=1)
    stdout_sha256: str = Field(pattern=SHA256_PATTERN)

    @field_validator("inputs")
    @classmethod
    def _check_inputs(cls, v: list[str]) -> list[str]:
        for rid in v:
            if not re.fullmatch(RECEIPT_ID_PATTERN, rid):
                raise ValueError(f"invalid receipt id in inputs: {rid!r}")
        return v


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=RECEIPT_ID_PATTERN)
    kind: Kind
    source: Source
    method: Method
    endpoint: str = Field(min_length=1)
    params: dict[str, Any]
    request_url: str | None
    public_url: str | None
    retrieved_at: str
    response_sha256: str = Field(pattern=SHA256_PATTERN)
    excerpt: Any
    values: list[Value] = Field(min_length=1)
    derived: Derived | None = None

    @field_validator("retrieved_at")
    @classmethod
    def _check_retrieved_at(cls, v: str) -> str:
        try:
            dt = datetime.fromisoformat(v)
        except ValueError as e:
            raise ValueError(f"retrieved_at is not ISO 8601: {v!r}") from e
        if dt.tzinfo is None:
            raise ValueError("retrieved_at must include a timezone")
        return v

    @model_validator(mode="after")
    def _check_kind(self) -> Receipt:
        if self.kind == "derived":
            if self.derived is None:
                raise ValueError("derived receipt requires 'derived'")
            if self.method != "COMPUTE":
                raise ValueError("derived receipt must use method COMPUTE")
            if self.source not in DERIVED_SOURCES:
                raise ValueError(f"derived receipt source must be one of {sorted(DERIVED_SOURCES)}")
        else:
            if self.derived is not None:
                raise ValueError("source receipt cannot have 'derived'")
            if self.method not in ("GET", "POST"):
                raise ValueError("source receipt must use method GET or POST")
            if self.source not in SOURCE_SOURCES:
                raise ValueError(f"source receipt source must be one of {sorted(SOURCE_SOURCES)}")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        # The schema forbids a "derived" key on source receipts, even as null.
        data = handler(self)
        if data.get("derived") is None:
            data.pop("derived", None)
        return data


def new_receipt_id() -> str:
    return "rcpt_" + secrets.token_hex(4)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_sha256(obj: Any) -> str:
    return sha256_bytes(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode())


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_source_receipt(
    *,
    source: Source,
    method: Method,
    endpoint: str,
    params: dict[str, Any],
    request_url: str | None,
    public_url: str | None,
    raw: bytes,
    excerpt: Any,
    values: list[Value],
) -> Receipt:
    return Receipt(
        id=new_receipt_id(),
        kind="source",
        source=source,
        method=method,
        endpoint=endpoint,
        params=params,
        request_url=request_url,
        public_url=public_url,
        retrieved_at=_utc_now(),
        response_sha256=sha256_bytes(raw),
        excerpt=excerpt,
        values=values,
    )


def make_derived_receipt(
    *,
    source: Source,
    endpoint: str,
    params: dict[str, Any],
    inputs: list[str],
    code: str,
    result: Any,
    stdout: str,
    values: list[Value],
) -> Receipt:
    return Receipt(
        id=new_receipt_id(),
        kind="derived",
        source=source,
        method="COMPUTE",
        endpoint=endpoint,
        params=params,
        request_url=None,
        public_url=None,
        retrieved_at=_utc_now(),
        response_sha256=canonical_sha256(result),
        excerpt=result,
        values=values,
        derived=Derived(inputs=inputs, code=code, stdout_sha256=sha256_bytes(stdout.encode())),
    )
