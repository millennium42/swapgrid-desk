"""Loopback API with an exact-host mode for isolated synthetic deployments."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import ipaddress
import io
import json
import math
import os
import re
import secrets
from pathlib import Path
import sqlite3
import threading
import time
from typing import Annotated, Callable, Literal, Union
from urllib.parse import urlsplit
import uuid

from fastapi import BackgroundTasks, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, StringConstraints, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from mpc import (
    CandidateOmission,
    Economics,
    FirmReservation,
    HORIZON_STEPS,
    InvalidPlan,
    MPCInput,
    MPCPlan,
    MPCPlanSet,
    PlannedCandidate,
    PackPower,
    PlanningError,
    ReserveStatus,
    SOLVER_TIME_LIMIT_MS,
    StalePlan,
    StepAction,
    _same_first_action,
    input_hash,
    plan_mpc_candidate_set,
    plan_mpc,
    validate_plan,
)
from scenarios import APPENDIX_A_MPC_PROFILE, REPLAY_INTERVALS, KnownTariffProfile, appendix_a
from provider_routing import (
    AttemptReservation,
    RoutingBudget,
    PlanToolOrAnswerRequest,
    PROVIDER_MODELS,
    ProviderCompletion,
    ProviderRouter,
    ProviderRoutingError,
)
from simulation import (
    AlreadyCommitted,
    Allocation,
    ChargeAllocation,
    InvalidPreview,
    Pack,
    Preview,
    Reservation,
    Simulation,
    StalePreview,
    SwapLedgerEntry,
)


SCENARIO_ID = "appendix-a"
SCENARIO_VERSION = "2.0"
MAX_EVENTS = 96
BASELINE_STRATEGY = "deterministic-baseline"
MPC_STRATEGY = "deterministic-mpc"
BENCHMARK_INTERVALS = HORIZON_STEPS
BENCHMARK_SWAP_CURSOR = 2
BENCHMARK_BUY_THRESHOLD = 0.35
BENCHMARK_SELL_THRESHOLD = 0.60
REPORT_CSV_VERSION = "swapgrid-report.csv.v1"
SESSION_COOKIE_NAME = "swapgrid_session"
SESSION_TTL_SECONDS = 86_400
COMMAND_LEASE_SECONDS = 60
BENCHMARK_FAMILY_STOCK_FLOORS_KWH = {"X": 4.25, "Y": 2.50}
LOCAL_WEB_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://localhost:4173",
]
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _validated_origin_list(values: list[str]) -> list[str]:
    origins: list[str] = []
    for value in values:
        origin = value.strip().rstrip("/")
        parsed = urlsplit(origin)
        try:
            parsed.port
        except ValueError as error:
            raise ValueError("Allowed web origins must be exact HTTP(S) origins; wildcards are not supported.") from error
        if (
            origin == "*"
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Allowed web origins must be exact HTTP(S) origins; wildcards are not supported.")
        origins.append(origin)
    return list(dict.fromkeys(origins))


def _validated_public_host(value: str | None) -> str:
    host = (value or "").strip().lower().rstrip(".")
    if not host or len(host) > 253 or any(not _HOST_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("APP_PUBLIC_HOST must be one exact DNS hostname without a scheme, port, or path.")
    return host


def _validated_loopback_trusted_peers(
    values: list[str] | None,
) -> frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    configured_values = values
    if configured_values is None:
        configured_values = os.environ.get("APP_LOOPBACK_TRUSTED_PEERS", "").split(",")
    peers: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for value in configured_values:
        candidate = value.strip()
        if not candidate:
            continue
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError as error:
            raise ValueError(
                "APP_LOOPBACK_TRUSTED_PEERS must contain exact private IP addresses."
            ) from error
        if not address.is_private or address.is_loopback or address.is_unspecified or address.is_multicast:
            raise ValueError(
                "APP_LOOPBACK_TRUSTED_PEERS must contain exact private IP addresses."
            )
        peers.add(address)
    return frozenset(peers)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False,
                 details: dict[str, object] | None = None) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details


class CommandLeaseLost(Exception):
    pass


class SchemaVersionError(RuntimeError):
    pass


class _PostgresRow(dict):
    """Mapping row with sqlite.Row-compatible integer indexing."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class _PostgresCursor:
    def __init__(self, cursor) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def fetchone(self):
        row = self._cursor.fetchone()
        return _PostgresRow(row) if row is not None else None

    def fetchall(self):
        return [_PostgresRow(row) for row in self._cursor.fetchall()]


class _PostgresConnection:
    """Small DB-API bridge for the existing parameterized SQLite query layer."""

    dialect = "postgres"

    def __init__(self, raw) -> None:
        self.raw = raw

    def execute(self, statement: str, parameters=()):
        # Application SQL uses bound `?` placeholders and never interpolates values.
        return _PostgresCursor(self.raw.execute(statement.replace("?", "%s"), parameters))

    def executemany(self, statement: str, parameters):
        return _PostgresCursor(self.raw.executemany(statement.replace("?", "%s"), parameters))

    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()

    def close(self) -> None:
        self.raw.close()


SCHEMA_VERSION = 7
POSTGRES_MIGRATIONS = (
    (1, "001_core_tables"),
    (2, "002_command_receipts_and_fencing"),
    (3, "003_candidate_sets_and_session_scope"),
    (4, "004_persisted_evaluation_rounds"),
    (5, "005_durable_evaluation_role_claims"),
    (6, "006_persisted_decision_role"),
    (7, "007_persisted_live_routing_budgets"),
)
EVALUATION_ROLE_LEASE_SECONDS = 30
DEFAULT_LIVE_ROUND_DEADLINE_SECONDS = 12.0
DEFAULT_LIVE_SESSION_ROUNDS = 3
DEFAULT_LIVE_SESSION_WINDOW_SECONDS = 900
DEFAULT_LIVE_MAX_CONCURRENT_ROUNDS = 2
DEFAULT_LIVE_ATTEMPTS_PER_DAY = 120
MAX_LIVE_HTTP_ATTEMPTS_PER_ROUND = 8
MAX_INITIAL_CALLS_PER_ROUND = 4
MAX_TOOL_CONTINUATIONS_PER_ROLE = 1


def _bounded_env_int(name: str, default: int, ceiling: int) -> int:
    raw = os.environ.get(name)
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, ceiling))


def _bounded_env_float(name: str, default: float, ceiling: float) -> float:
    raw = os.environ.get(name)
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    if not math.isfinite(value) or value <= 0:
        value = default
    return min(value, ceiling)


def live_routing_limits() -> dict[str, int | float]:
    global_daily = _bounded_env_int(
        "LIVE_ATTEMPTS_PER_DAY", DEFAULT_LIVE_ATTEMPTS_PER_DAY,
        DEFAULT_LIVE_ATTEMPTS_PER_DAY,
    )
    return {
        "deadline_seconds": _bounded_env_float(
            "LIVE_ROUND_DEADLINE_SECONDS", DEFAULT_LIVE_ROUND_DEADLINE_SECONDS,
            DEFAULT_LIVE_ROUND_DEADLINE_SECONDS,
        ),
        "http_timeout_seconds": _bounded_env_float("LIVE_HTTP_TIMEOUT_SECONDS", 3.5, 12.0),
        "attempts_per_round": _bounded_env_int(
            "LIVE_HTTP_ATTEMPTS_PER_ROUND", MAX_LIVE_HTTP_ATTEMPTS_PER_ROUND,
            MAX_LIVE_HTTP_ATTEMPTS_PER_ROUND,
        ),
        "initial_calls_per_round": _bounded_env_int(
            "LIVE_INITIAL_CALLS_PER_ROUND", MAX_INITIAL_CALLS_PER_ROUND,
            MAX_INITIAL_CALLS_PER_ROUND,
        ),
        "rounds_per_session": _bounded_env_int(
            "LIVE_ROUNDS_PER_SESSION", DEFAULT_LIVE_SESSION_ROUNDS,
            DEFAULT_LIVE_SESSION_ROUNDS,
        ),
        "session_window_seconds": _bounded_env_int(
            "LIVE_SESSION_WINDOW_SECONDS", DEFAULT_LIVE_SESSION_WINDOW_SECONDS,
            DEFAULT_LIVE_SESSION_WINDOW_SECONDS,
        ),
        "max_concurrent_rounds": _bounded_env_int(
            "LIVE_MAX_CONCURRENT_ROUNDS", DEFAULT_LIVE_MAX_CONCURRENT_ROUNDS,
            DEFAULT_LIVE_MAX_CONCURRENT_ROUNDS,
        ),
        "attempts_per_day": global_daily,
        "groq_attempts_per_day": min(global_daily, _bounded_env_int(
            "LIVE_GROQ_ATTEMPTS_PER_DAY", global_daily, DEFAULT_LIVE_ATTEMPTS_PER_DAY,
        )),
        "cloudflare_attempts_per_day": min(global_daily, _bounded_env_int(
            "LIVE_CLOUDFLARE_ATTEMPTS_PER_DAY", global_daily, DEFAULT_LIVE_ATTEMPTS_PER_DAY,
        )),
        "gemini_attempts_per_day": min(global_daily, _bounded_env_int(
            "LIVE_GEMINI_ATTEMPTS_PER_DAY", global_daily, DEFAULT_LIVE_ATTEMPTS_PER_DAY,
        )),
    }


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


ExpectedVersion = Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]
IdempotencyKey = Annotated[
    StrictStr,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]
ReservationId = Annotated[
    StrictStr,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]
DueAt = Annotated[StrictStr, StringConstraints(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
EnergyKwh = Annotated[StrictInt | StrictFloat, Field(ge=0, le=10, allow_inf_nan=False)]
PowerKw = Annotated[StrictInt | StrictFloat, Field(ge=0, allow_inf_nan=False)]
TariffBrlPerKwh = Annotated[StrictInt | StrictFloat, Field(allow_inf_nan=False)]
UuidToken = Annotated[
    StrictStr,
    StringConstraints(
        min_length=36, max_length=36,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    ),
]


class CreateRunRequest(StrictRequest):
    scenario_id: Literal["appendix-a"]
    version: Literal["2.0"]


class StepRequest(StrictRequest):
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    decision_id: UuidToken | None = None
    candidate_id: UuidToken | None = None


class PlanRequest(StrictRequest):
    pass


MarketRiskCode = Literal[
    "GROSS_SPREAD_POSITIVE",
    "GROSS_SPREAD_NEGATIVE",
    "NO_FUTURE_PRICE_SIGNAL",
    "INSUFFICIENT_EVIDENCE",
]
MARKET_ASSESSMENT_VERSION = "market-assessment.v2"
ServiceRiskCode = Literal[
    "DEADLINE_PASSED",
    "DEADLINE_AT_RISK",
    "FAMILY_COMPATIBILITY_GAP",
    "DISPATCHABLE_STOCK_SHORTFALL",
]
SERVICE_ASSESSMENT_VERSION = "service-assessment.v2"
MARKET_PROVIDER = "groq"
MARKET_MODEL = "openai/gpt-oss-20b"
MARKET_RISK_CODES = [
    "GROSS_SPREAD_POSITIVE",
    "GROSS_SPREAD_NEGATIVE",
    "NO_FUTURE_PRICE_SIGNAL",
    "INSUFFICIENT_EVIDENCE",
]
SERVICE_RISK_CODES = [
    "DEADLINE_PASSED",
    "DEADLINE_AT_RISK",
    "FAMILY_COMPATIBILITY_GAP",
    "DISPATCHABLE_STOCK_SHORTFALL",
]
HealthCapacityRiskCode = Literal[
    "PACK_UNAVAILABLE",
    "PACK_QUARANTINED",
    "NO_EXPORT_HEADROOM",
]
HEALTH_CAPACITY_ASSESSMENT_VERSION = "health-capacity-assessment.v1"
HEALTH_CAPACITY_SPECIALIST_VERSION = "health-capacity-specialist.v1"
HEALTH_CAPACITY_RISK_CODES = [
    "PACK_UNAVAILABLE",
    "PACK_QUARANTINED",
    "NO_EXPORT_HEADROOM",
]
HealthCapacityRecommendationCode = Literal[
    "KEEP_UNAVAILABLE",
    "KEEP_QUARANTINED",
    "REDUCE_EXPORT_TO_ZERO",
]
HEALTH_CAPACITY_RECOMMENDATION_RISK = {
    "KEEP_UNAVAILABLE": "PACK_UNAVAILABLE",
    "KEEP_QUARANTINED": "PACK_QUARANTINED",
    "REDUCE_EXPORT_TO_ZERO": "NO_EXPORT_HEADROOM",
}
DECISION_AGENT_VERSION = "decision-agent.v2"
DECISION_AGENT_SOURCE = "LOCAL_DETERMINISTIC_POLICY"
MPC_CANDIDATE_SET_VERSION = "mpc-candidate-set.v2"
DECISION_CANDIDATE_SET_VERSION = "decision-candidate-set.v2"
DecisionCandidateId = UuidToken
Sha256Digest = Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
CandidateSetId = Annotated[
    StrictStr,
    StringConstraints(
        min_length=36, max_length=36,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    ),
]
DecisionAction = Literal["BUY", "HOLD", "SELL"]
DecisionReasonCode = Literal[
    "PHYSICAL_VALIDATED",
    "SERVICE_PRIORITY",
    "ADJUSTED_MARGIN",
    "LOWER_CYCLING_TIEBREAK",
    "FEWER_MODE_CHANGES_TIEBREAK",
    "SINGLE_CANDIDATE",
    "QUOTE_ONLY",
    "PLAN_ABSENT",
    "STALE_SNAPSHOT",
    "CANDIDATE_SET_INVALID",
    "CANDIDATE_NOT_EMITTED",
    "CANDIDATE_INVALID",
    "ALL_CANDIDATES_INFEASIBLE",
    "MODEL_UNAVAILABLE",
]
DecisionFallbackCode = Literal[
    "NONE",
    "PLAN_REQUIRED",
    "STALE_PLAN",
    "INVALID_CANDIDATE_SET",
    "CANDIDATE_NOT_EMITTED",
    "INVALID_PLAN",
    "ALL_CANDIDATES_INFEASIBLE",
]
_MARKET_SUMMARY_FORBIDDEN = re.compile(
    r"\d|R\$|\b(?:BRL|USD|EUR|reais?|dollars?|euros?|kW|kWh|MW|MWh|watts?|kilowatts?|megawatts?|"
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
    r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
    r"hundred|thousand|million|billion|um|uma|dois|duas|tr[eê]s|quatro|cinco|seis|sete|oito|nove|"
    r"dez|onze|doze|treze|catorze|quatorze|quinze|dezesseis|dezessete|dezoito|dezenove|vinte|trinta|"
    r"quarenta|cinquenta|sessenta|setenta|oitenta|noventa|cem|cento|mil|milh(?:ão|ões))\b|market\.[\w.-]+",
    re.IGNORECASE,
)


class MarketAssessment(StrictRequest):
    contract_version: Literal["market-assessment.v2"]
    snapshot_version: ExpectedVersion
    input_hash: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    summary: Annotated[StrictStr, StringConstraints(min_length=1, max_length=360)]
    risk_codes: list[MarketRiskCode] = Field(max_length=4)
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=5)

    @model_validator(mode="after")
    def validate_lists(self):
        if len(set(self.risk_codes)) != len(self.risk_codes):
            raise ValueError("risk_codes must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence_ids must be unique")
        if self.status == "ABSTAIN" and (self.risk_codes or self.evidence_ids):
            raise ValueError("abstentions cannot assert risks or evidence")
        if self.status == "OK" and self.risk_codes:
            raise ValueError("OK assessments cannot include risks")
        if self.status == "DEGRADED" and not self.risk_codes:
            raise ValueError("degraded assessments require risks")
        if self.status != "ABSTAIN" and not self.evidence_ids:
            raise ValueError("non-abstaining assessments require evidence")
        if _MARKET_SUMMARY_FORBIDDEN.search(self.summary):
            raise ValueError("market summaries cannot generate prices or evidence IDs")
        return self


MarketUnavailableReason = Literal[
    "provider_disabled", "secret_missing", "eligibility_unconfirmed", "provider_unavailable",
    "invalid_response", "snapshot_changed", "no_market_data", "deadline_exceeded",
    "budget_exhausted", "live_quota_exhausted", "daily_quota_exhausted",
    "provider_daily_quota_exhausted", "live_concurrency_limited",
]


class MarketAssessmentResponse(MarketAssessment):
    availability: Literal["LIVE", "PROVIDER_FALLBACK", "DETERMINISTIC", "UNAVAILABLE"]
    provider: Literal["groq", "cloudflare", "gemini"] | None
    model: Literal[
        "openai/gpt-oss-20b", "@cf/openai/gpt-oss-20b", "gemini-3.5-flash-lite",
    ] | None
    unavailable_reason: MarketUnavailableReason | None
    fallback_reason: MarketUnavailableReason | None = None

    @model_validator(mode="after")
    def validate_availability(self):
        if self.availability in {"LIVE", "PROVIDER_FALLBACK"}:
            if (self.provider is None or self.model is None
                    or PROVIDER_MODELS.get(self.provider) != self.model
                    or self.unavailable_reason is not None or self.fallback_reason is not None):
                raise ValueError("live responses require a validated provider and model")
        elif self.availability == "DETERMINISTIC":
            if (self.status == "ABSTAIN" or self.provider is not None or self.model is not None
                    or self.unavailable_reason is not None or self.fallback_reason not in {
                        "provider_disabled", "secret_missing", "eligibility_unconfirmed",
                        "provider_unavailable", "invalid_response", "deadline_exceeded",
                        "budget_exhausted", "live_quota_exhausted", "daily_quota_exhausted",
                        "provider_daily_quota_exhausted", "live_concurrency_limited",
                    }):
                raise ValueError("deterministic responses require local evidence and a fallback reason")
        elif self.status != "ABSTAIN" or self.provider is not None or self.model is not None or not self.unavailable_reason:
            raise ValueError("unavailable responses must abstain without a provider")
        elif self.fallback_reason is not None:
            raise ValueError("unavailable responses cannot carry a deterministic fallback reason")
        return self


class ServiceAssessment(StrictRequest):
    contract_version: Literal["service-assessment.v2"]
    snapshot_version: ExpectedVersion
    input_hash: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    risk_codes: list[ServiceRiskCode] = Field(max_length=4)
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=12)

    @model_validator(mode="after")
    def validate_lists(self):
        if len(set(self.risk_codes)) != len(self.risk_codes):
            raise ValueError("risk_codes must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence_ids must be unique")
        if self.status == "ABSTAIN" and (self.risk_codes or self.evidence_ids):
            raise ValueError("abstentions cannot assert risks or evidence")
        if self.status == "OK" and self.risk_codes:
            raise ValueError("OK assessments cannot include risks")
        if self.status == "DEGRADED" and not self.risk_codes:
            raise ValueError("degraded assessments require risks")
        if self.status != "ABSTAIN" and not self.evidence_ids:
            raise ValueError("validated assessments require evidence")
        return self


class ServiceAssessmentResponse(ServiceAssessment):
    availability: Literal["LIVE", "PROVIDER_FALLBACK", "DETERMINISTIC", "UNAVAILABLE"]
    provider: Literal["groq", "cloudflare", "gemini"] | None
    model: Literal[
        "openai/gpt-oss-20b", "@cf/openai/gpt-oss-20b", "gemini-3.5-flash-lite",
    ] | None
    unavailable_reason: Literal[
        "provider_disabled", "secret_missing", "eligibility_unconfirmed", "provider_unavailable",
        "invalid_response", "snapshot_changed"
    ] | None
    fallback_reason: Literal[
        "provider_disabled", "secret_missing", "eligibility_unconfirmed", "provider_unavailable",
        "invalid_response", "deadline_exceeded", "budget_exhausted", "live_quota_exhausted",
        "daily_quota_exhausted", "provider_daily_quota_exhausted", "live_concurrency_limited"
    ] | None = None

    @model_validator(mode="after")
    def validate_availability(self):
        if self.availability in {"LIVE", "PROVIDER_FALLBACK"}:
            if (self.provider is None or self.model is None
                    or PROVIDER_MODELS.get(self.provider) != self.model
                    or self.unavailable_reason is not None or self.fallback_reason is not None):
                raise ValueError("live responses require a validated provider and model")
        elif self.availability == "DETERMINISTIC":
            if (self.status == "ABSTAIN" or self.provider is not None or self.model is not None
                    or self.unavailable_reason is not None or self.fallback_reason is None):
                raise ValueError("deterministic responses require local evidence and a fallback reason")
        elif self.status != "ABSTAIN" or self.provider is not None or self.model is not None or not self.unavailable_reason:
            raise ValueError("unavailable responses must abstain without a provider")
        elif self.fallback_reason is not None:
            raise ValueError("unavailable responses cannot carry a deterministic fallback reason")
        return self


HealthValue = Annotated[StrictFloat, Field(ge=0, le=1_000_000, allow_inf_nan=False)]


class HealthCapacityPackObservation(StrictRequest):
    pack_id: Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]
    availability_status: Literal["AVAILABLE", "UNAVAILABLE", "QUARANTINED"]
    energy_kwh: HealthValue
    maximum_stored_energy_kwh: HealthValue | None
    minimum_reserve_kwh: HealthValue
    energy_above_reserve_kwh: HealthValue
    export_headroom_kwh: HealthValue
    configured_charge_limit_kw: HealthValue
    configured_export_limit_kw: HealthValue
    throughput_proxy_kwh: HealthValue
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def validate_evidence(self):
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("observation evidence IDs must be unique")
        return self


class HealthCapacityRecommendation(StrictRequest):
    pack_id: Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]
    code: HealthCapacityRecommendationCode
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(min_length=1, max_length=1)


class HealthCapacityAssessmentResponse(StrictRequest):
    contract_version: Literal["health-capacity-assessment.v1"]
    snapshot_version: ExpectedVersion
    input_hash: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    risk_codes: list[HealthCapacityRiskCode] = Field(max_length=3)
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=384)
    observations: list[HealthCapacityPackObservation] = Field(max_length=120)
    recommendations: list[HealthCapacityRecommendation] = Field(max_length=120)
    wear_proxy_method: Literal["CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH"]
    source: Literal["LOCAL_SYNTHETIC_RULES"]
    abstain_reason: Literal["INVALID_SNAPSHOT", "INVALID_RESPONSE", "SNAPSHOT_CHANGED"] | None

    @model_validator(mode="after")
    def validate_assessment(self):
        if len(set(self.risk_codes)) != len(self.risk_codes):
            raise ValueError("risk codes must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence IDs must be unique")
        if self.status == "ABSTAIN":
            if self.risk_codes or self.evidence_ids or self.observations or self.recommendations:
                raise ValueError("abstentions cannot include risks, evidence, observations, or recommendations")
            if self.abstain_reason is None:
                raise ValueError("abstentions require a reason")
            return self
        if self.abstain_reason is not None or not self.observations or not self.evidence_ids:
            raise ValueError("validated assessments require observations and evidence without an abstain reason")
        if any(not set(item.evidence_ids).issubset(self.evidence_ids) for item in self.observations):
            raise ValueError("observation evidence must be included in the assessment allowlist")
        if any(not set(item.evidence_ids).issubset(self.evidence_ids) for item in self.recommendations):
            raise ValueError("recommendation evidence must be included in the assessment allowlist")
        if self.status == "OK" and (self.risk_codes or self.recommendations):
            raise ValueError("OK assessments cannot include risks or recommendations")
        if self.status == "DEGRADED" and not self.risk_codes:
            raise ValueError("degraded assessments require risks")
        expected_risks = {
            HEALTH_CAPACITY_RECOMMENDATION_RISK[item.code]
            for item in self.recommendations
        }
        if not expected_risks.issubset(self.risk_codes):
            raise ValueError("recommendations must be supported by a risk code")
        return self


HealthCapacitySpecialistFallbackReason = Literal[
    "provider_disabled", "secret_missing", "eligibility_unconfirmed", "provider_unavailable",
    "invalid_response", "deadline_exceeded", "budget_exhausted", "live_quota_exhausted",
    "daily_quota_exhausted", "provider_daily_quota_exhausted", "live_concurrency_limited",
]


class HealthCapacitySpecialistResult(StrictRequest):
    """The only fields a provider may return for the health specialist."""

    contract_version: Literal["health-capacity-specialist.v1"]
    snapshot_version: ExpectedVersion
    input_hash: Sha256Digest
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    risk_codes: list[HealthCapacityRiskCode] = Field(max_length=3)
    evidence_ids: list[Annotated[StrictStr, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=384)

    @model_validator(mode="after")
    def validate_specialist_result(self):
        if len(set(self.risk_codes)) != len(self.risk_codes):
            raise ValueError("health specialist risk codes must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("health specialist evidence IDs must be unique")
        if self.status == "ABSTAIN":
            if self.risk_codes or self.evidence_ids:
                raise ValueError("health specialist abstentions cannot assert risks or evidence")
        elif self.status == "OK":
            if self.risk_codes or not self.evidence_ids:
                raise ValueError("OK health assessments require evidence and cannot include risks")
        elif not self.risk_codes or not self.evidence_ids:
            raise ValueError("degraded health assessments require risks and evidence")
        return self


class HealthCapacitySpecialistAssessmentResponse(HealthCapacitySpecialistResult):
    availability: Literal["LIVE", "PROVIDER_FALLBACK", "DETERMINISTIC"]
    provider: Literal["groq", "cloudflare", "gemini"] | None
    model: Literal[
        "openai/gpt-oss-20b", "@cf/openai/gpt-oss-20b", "gemini-3.5-flash-lite",
    ] | None
    fallback_reason: HealthCapacitySpecialistFallbackReason | None = None

    @model_validator(mode="after")
    def validate_availability(self):
        if self.availability in {"LIVE", "PROVIDER_FALLBACK"}:
            if (
                self.provider is None
                or self.model is None
                or PROVIDER_MODELS.get(self.provider) != self.model
                or self.fallback_reason is not None
            ):
                raise ValueError("provider assessments require a matching provider and model")
        elif (
            self.status == "ABSTAIN"
            or self.provider is not None
            or self.model is not None
            or self.fallback_reason is None
        ):
            raise ValueError("deterministic health assessments require local evidence and a fallback reason")
        return self


EvaluationRole = Literal["market", "service", "health_capacity", "decision"]
EVALUATION_DECISION_VERSION = "evaluation-decision.v1"


class EvaluationDecisionAssessment(StrictRequest):
    contract_version: Literal["evaluation-decision.v1"]
    source: Literal["LOCAL_DETERMINISTIC_POLICY"]
    snapshot_version: ExpectedVersion
    input_hash: Sha256Digest
    candidate_set_hash: Sha256Digest | None
    candidate_ids: list[DecisionCandidateId] = Field(max_length=3)
    selected_candidate_id: DecisionCandidateId | None
    candidate_count: StrictInt = Field(ge=0, le=3)
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    decision: Literal["QUOTE", "ABSTAIN"]
    recommended_action: DecisionAction | None
    preview_only: Literal[True]
    reason_codes: list[DecisionReasonCode] = Field(min_length=1, max_length=8)
    evidence_ids: list[StrictStr] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_decision(self):
        if len(set(self.candidate_ids)) != len(self.candidate_ids):
            raise ValueError("decision candidate IDs must be unique")
        if self.candidate_count != len(self.candidate_ids):
            raise ValueError("decision candidate count must match its emitted set")
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise ValueError("decision reason codes must be unique")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("decision evidence IDs must be unique")
        if "decision.snapshot.version" not in self.evidence_ids:
            raise ValueError("decision must cite the current snapshot version")

        if self.status in {"OK", "DEGRADED"}:
            if (
                self.decision != "QUOTE"
                or self.selected_candidate_id is None
                or self.selected_candidate_id not in self.candidate_ids
                or self.candidate_set_hash is None
                or self.recommended_action is None
                or len(self.candidate_ids) < 1
            ):
                raise ValueError("selected decisions must be a bound preview quote")
            prefix = f"decision.candidate.{self.selected_candidate_id}."
            allowed_evidence = {"decision.snapshot.version"} | {
                f"{prefix}{suffix}" for suffix in (
                    "action", "physical", "plan_hash", "service",
                    "first_action_service", "margin_brl", "cycling_dc_kwh", "mode_changes",
                )
            }
            required_evidence = {
                "decision.snapshot.version",
                f"{prefix}action",
                f"{prefix}physical",
                f"{prefix}plan_hash",
                f"{prefix}margin_brl",
            }
            if not required_evidence.issubset(self.evidence_ids):
                raise ValueError("selected decisions must cite bounded candidate evidence")
        else:
            if (
                self.decision != "ABSTAIN"
                or self.selected_candidate_id is not None
                or self.recommended_action is not None
            ):
                raise ValueError("abstentions cannot select a candidate or action")
            allowed_evidence = {"decision.snapshot.version"}

        if not set(self.evidence_ids).issubset(allowed_evidence):
            raise ValueError("decision evidence is outside the selected candidate allowlist")
        return self


EvaluationRoleAssessment = Annotated[
    Union[
        MarketAssessmentResponse,
        ServiceAssessmentResponse,
        HealthCapacityAssessmentResponse,
        HealthCapacitySpecialistAssessmentResponse,
        EvaluationDecisionAssessment,
    ],
    Field(discriminator="contract_version"),
]


class EvaluationBrief(StrictRequest):
    role: EvaluationRole
    round_input_hash: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    assessment: EvaluationRoleAssessment
    routing: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_role_contract(self):
        expected_contract = {
            "market": MARKET_ASSESSMENT_VERSION,
            "service": SERVICE_ASSESSMENT_VERSION,
            "decision": EVALUATION_DECISION_VERSION,
        }.get(self.role)
        if self.role == "health_capacity":
            if self.assessment.contract_version not in {
                HEALTH_CAPACITY_ASSESSMENT_VERSION,
                HEALTH_CAPACITY_SPECIALIST_VERSION,
            }:
                raise ValueError("evaluation brief role does not match its assessment contract")
            return self
        if self.assessment.contract_version != expected_contract:
            raise ValueError("evaluation brief role does not match its assessment contract")
        return self


class EvaluationRoleState(StrictRequest):
    role: EvaluationRole
    status: Literal["pending", "running", "retry", "completed", "stale"]
    failure_code: Literal[
        "provider_disabled", "secret_missing", "eligibility_unconfirmed", "provider_unavailable",
        "invalid_response", "invalid_snapshot", "snapshot_changed",
    ] | None
    brief: EvaluationBrief | None

    @model_validator(mode="after")
    def validate_state(self):
        if (self.status == "completed") != (self.brief is not None):
            raise ValueError("only completed evaluation roles may contain a brief")
        if self.brief is not None and self.brief.role != self.role:
            raise ValueError("evaluation role state must match its saved brief")
        if self.status == "retry" and self.failure_code is None:
            raise ValueError("retryable evaluation roles require a safe failure code")
        return self


class S07SafetyFallback(StrictRequest):
    mode: Literal["HOLD"]
    effective_export_kw: Literal[0.0]
    reason_code: Literal["MODEL_UNAVAILABLE"]
    message: StrictStr = Field(min_length=20, max_length=240)


class EvaluationRoundResponse(StrictRequest):
    contract_version: Literal["evaluation-round.v1"]
    round_id: UuidToken
    run_id: UuidToken
    snapshot_version: ExpectedVersion
    input_hash: Annotated[StrictStr, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    status: Literal["running", "retry", "complete", "stale"]
    roles: list[EvaluationRoleState] = Field(min_length=4, max_length=4)
    pending_roles: list[EvaluationRole] = Field(max_length=4)
    safety_fallback: S07SafetyFallback | None
    created_at: StrictStr
    updated_at: StrictStr

    @model_validator(mode="after")
    def validate_roles(self):
        expected = {"market", "service", "health_capacity", "decision"}
        if {item.role for item in self.roles} != expected:
            raise ValueError("evaluation round must contain one state for each role")
        actual_pending = [
            item.role for item in self.roles
            if item.status != "completed"
            and not (item.role == "decision" and item.status == "pending")
        ]
        if set(self.pending_roles) != set(actual_pending):
            raise ValueError("pending roles must match the persisted checkpoints")
        if self.status == "complete" and self.pending_roles:
            raise ValueError("completed evaluation rounds cannot have pending roles")
        return self


class DecisionRequest(StrictRequest):
    snapshot_version: ExpectedVersion
    candidate_set_id: CandidateSetId | None = None
    candidate_ids: list[DecisionCandidateId] = Field(default_factory=list, max_length=3)
    candidate_hashes: dict[DecisionCandidateId, Sha256Digest] = Field(
        default_factory=dict, max_length=3,
    )
    input_hash: Sha256Digest | None = None
    candidate_set_hash: Sha256Digest | None = None

    @model_validator(mode="after")
    def validate_candidate_set(self):
        if len(set(self.candidate_ids)) != len(self.candidate_ids):
            raise ValueError("candidate IDs must be unique")
        if self.candidate_ids and (
            self.candidate_set_id is None or self.input_hash is None
            or self.candidate_set_hash is None
            or set(self.candidate_hashes) != set(self.candidate_ids)
        ):
            raise ValueError("candidate sets require a set ID, input hash, set hash, and one plan hash per ID")
        if not self.candidate_ids and (
            self.candidate_set_id is not None or self.input_hash is not None
            or self.candidate_set_hash is not None or self.candidate_hashes
        ):
            raise ValueError("empty candidate sets cannot claim plan hashes")
        return self


class DecisionEvidence(StrictRequest):
    evidence_id: Annotated[StrictStr, StringConstraints(min_length=1, max_length=192)]
    value: StrictBool | StrictInt | StrictFloat | StrictStr

    @model_validator(mode="after")
    def validate_finite_value(self):
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("decision evidence values must be finite")
        return self


class DecisionAgentResponse(StrictRequest):
    contract_version: Literal["decision-agent.v2"]
    source: Literal["LOCAL_DETERMINISTIC_POLICY"]
    snapshot_version: ExpectedVersion
    input_hash: Sha256Digest | None
    candidate_set_id: CandidateSetId | None
    candidate_ids: list[DecisionCandidateId] = Field(max_length=3)
    candidate_set_hash: Sha256Digest | None
    candidate_hash: Sha256Digest | None
    decision_id: UuidToken | None
    candidate_id: DecisionCandidateId | None
    candidate_count: StrictInt = Field(ge=0, le=3)
    status: Literal["OK", "DEGRADED", "ABSTAIN"]
    decision: Literal["QUOTE", "ABSTAIN"]
    recommended_action: DecisionAction | None
    preview_only: Literal[True]
    reason_codes: list[DecisionReasonCode] = Field(min_length=1, max_length=8)
    evidence: list[DecisionEvidence] = Field(max_length=192)
    fallback_code: DecisionFallbackCode

    @model_validator(mode="after")
    def validate_decision(self):
        evidence_ids = [item.evidence_id for item in self.evidence]
        if len(set(evidence_ids)) != len(evidence_ids):
            raise ValueError("decision evidence IDs must be unique")
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise ValueError("decision reason codes must be unique")
        if self.status in {"OK", "DEGRADED"}:
            if (self.decision != "QUOTE" or self.candidate_id is None
                    or self.decision_id is None
                    or self.candidate_set_id is None
                    or self.candidate_id not in self.candidate_ids
                    or self.candidate_count != len(self.candidate_ids)
                    or self.input_hash is None or self.candidate_set_hash is None
                    or self.candidate_hash is None
                    or self.recommended_action is None or self.fallback_code != "NONE"
                    or self.candidate_count < 1 or not evidence_ids):
                raise ValueError("selected decisions must be a bound, evidence-backed quote")
            evidence_by_id = {item.evidence_id: item.value for item in self.evidence}
            if evidence_by_id.get("decision.snapshot.version") != self.snapshot_version:
                raise ValueError("selected decisions must cite the current snapshot version")
            candidate_prefix = f"decision.candidate.{self.candidate_id}."
            margin = evidence_by_id.get(f"{candidate_prefix}margin_brl")
            if (evidence_by_id.get(f"{candidate_prefix}physical") is not True
                    or evidence_by_id.get(f"{candidate_prefix}action") != self.recommended_action
                    or evidence_by_id.get(f"{candidate_prefix}plan_hash") != self.candidate_hash
                    or isinstance(margin, bool) or not isinstance(margin, (int, float))):
                raise ValueError("selected decisions must cite physical, action, and margin evidence")
            expected_status = "DEGRADED" if margin < -1e-9 else "OK"
            if self.status != expected_status:
                raise ValueError("decision status must match adjusted first-step margin evidence")
        elif (self.decision != "ABSTAIN" or self.decision_id is not None
              or self.candidate_id is not None
              or self.recommended_action is not None or self.fallback_code == "NONE"):
            raise ValueError("abstentions must identify a fallback and select no candidate")
        elif ((self.candidate_set_id is None and self.candidate_ids)
              or (self.candidate_set_id is not None
                  and self.candidate_count != len(self.candidate_ids))):
            raise ValueError("abstention set metadata must refer to one complete emitted set")
        return self


MarketCompletion = Callable[
    [dict[str, object], dict[str, object]], str | ProviderCompletion,
]


@dataclass(frozen=True)
class DeterministicAssessmentCompletion:
    content: str
    reason: MarketUnavailableReason


class MarketProviderError(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


@dataclass
class RoundRoutingContext:
    store: "Store"
    budget_id: str
    session_id: str
    snapshot_version: int
    round_input_hash: str
    deadline_at: str
    limits: dict[str, int | float]
    receipts: dict[str, dict[str, object]] = field(default_factory=dict)
    attempts_used: int = 0
    task_ids: dict[str, str] = field(default_factory=dict)
    budget: RoutingBudget = field(init=False)

    def __post_init__(self) -> None:
        deadline = datetime.fromisoformat(self.deadline_at.replace("Z", "+00:00"))
        remaining = max(0.0, deadline.timestamp() - time.time())
        self.budget = RoutingBudget(
            max_http_attempts=int(self.limits["attempts_per_round"]),
            request_timeout_seconds=float(self.limits["http_timeout_seconds"]),
            deadline_monotonic=time.monotonic() + remaining,
            max_continuations_per_role=MAX_TOOL_CONTINUATIONS_PER_ROLE,
            reserve_attempt=self.reserve_attempt,
            finish_attempt=self.finish_attempt,
            reserve_continuation=self.reserve_continuation,
        )

    def task_id(self, role: str, input_version: int, input_hash: str) -> str:
        return self.task_ids.setdefault(
            role,
            str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"swapgrid-plan:{self.budget_id}:{role}:{input_version}:{input_hash}",
            )),
        )

    def reserve_attempt(self, role: str, provider: str, model: str, task_id: str) -> AttemptReservation:
        reservation = self.store.reserve_model_provider_attempt(
            budget_id=self.budget_id,
            session_id=self.session_id,
            role=role,
            task_id=task_id,
            provider=provider,
            model=model,
            limits=self.limits,
        )
        self.attempts_used = max(self.attempts_used, reservation.attempt_index)
        return reservation

    def finish_attempt(
        self,
        reservation: AttemptReservation,
        provider: str,
        status: str,
        usage: dict[str, object],
        latency_ms: int,
        retry_after_seconds: float | None,
    ) -> None:
        self.store.finish_model_provider_attempt(
            reservation, provider, status, usage, latency_ms, retry_after_seconds,
        )

    def reserve_continuation(self, role: str) -> bool:
        return self.store.reserve_model_continuation(self.budget_id, role)

    def record_provider(self, role: str, completion: ProviderCompletion) -> None:
        self.receipts[role] = {
            "task_id": completion.task_id,
            "input_version": completion.input_version,
            "input_hash": completion.input_hash,
            "allowed_tools": list(completion.allowed_tools),
            "provider": completion.provider,
            "model": completion.model,
            "usage": completion.usage,
            "latency_ms": completion.latency_ms,
            "status": completion.status,
            "availability": "PROVIDER_FALLBACK" if completion.fallback else "LIVE",
            "fallback_reason": None,
            "budget": self.budget_receipt(),
        }

    def record_deterministic(
        self, role: str, input_version: int, input_hash: str, reason: str,
    ) -> None:
        self.receipts[role] = {
            "task_id": self.task_id(role, input_version, input_hash),
            "input_version": input_version,
            "input_hash": input_hash,
            "allowed_tools": [],
            "provider": None,
            "model": None,
            "usage": {"input_tokens": None, "output_tokens": None, "basis": "not_applicable"},
            "latency_ms": 0,
            "status": "deterministic",
            "availability": "DETERMINISTIC",
            "fallback_reason": reason,
            "budget": self.budget_receipt(),
        }

    def receipt_for(self, role: str, role_input_hash: str) -> dict[str, object]:
        receipt = self.receipts.get(role)
        if receipt is None or receipt.get("input_hash") != role_input_hash:
            self.record_deterministic(role, self.snapshot_version, role_input_hash, "provider_disabled")
            receipt = self.receipts[role]
        return receipt

    def budget_receipt(self) -> dict[str, object]:
        return {
            "max_http_attempts": int(self.limits["attempts_per_round"]),
            "attempts_used": self.attempts_used,
            "max_initial_calls": int(self.limits["initial_calls_per_round"]),
            "max_continuations_per_role": MAX_TOOL_CONTINUATIONS_PER_ROLE,
            "deadline_at": self.deadline_at,
        }


_ACTIVE_ROUTING_CONTEXT: ContextVar[RoundRoutingContext | None] = ContextVar(
    "swapgrid_active_routing_context", default=None,
)


def _validated_market_assessment(
    raw: str,
    payload: dict[str, object],
    allowed_evidence_ids: list[str],
    risk_evidence: dict[str, set[str]],
) -> MarketAssessment:
    assessment = MarketAssessment.model_validate_json(raw)
    expected_risk_codes = set(risk_evidence)
    if (
        assessment.contract_version != MARKET_ASSESSMENT_VERSION
        or assessment.snapshot_version != payload["snapshot_version"]
        or assessment.input_hash != payload["input_hash"]
        or not set(assessment.evidence_ids).issubset(allowed_evidence_ids)
        or (
            assessment.status != "ABSTAIN"
            and set(assessment.risk_codes) != expected_risk_codes
        )
        or any(
            not set(assessment.evidence_ids).intersection(risk_evidence[code])
            for code in assessment.risk_codes
        )
    ):
        raise ValueError("assessment does not match its input snapshot")
    return assessment


def _validated_service_assessment(
    raw: str,
    payload: dict[str, object],
    allowed_evidence_ids: list[str],
    risk_evidence: dict[str, set[str]],
) -> ServiceAssessment:
    assessment = ServiceAssessment.model_validate_json(raw)
    expected_risk_codes = set(payload["allowed_risk_codes"])
    if (
        assessment.contract_version != SERVICE_ASSESSMENT_VERSION
        or assessment.snapshot_version != payload["snapshot_version"]
        or assessment.input_hash != payload["input_hash"]
        or not set(assessment.evidence_ids).issubset(allowed_evidence_ids)
        or (
            assessment.status != "ABSTAIN"
            and set(assessment.risk_codes) != expected_risk_codes
        )
        or any(
            not set(assessment.evidence_ids).intersection(risk_evidence[code])
            for code in assessment.risk_codes
        )
    ):
        raise ValueError("assessment does not match its input snapshot")
    return assessment


def _validated_health_capacity_specialist(
    raw: str,
    payload: dict[str, object],
    allowed_evidence_ids: list[str],
    risk_evidence: dict[str, set[str]],
) -> HealthCapacitySpecialistResult:
    assessment = HealthCapacitySpecialistResult.model_validate_json(raw)
    expected_risk_codes = set(payload["allowed_risk_codes"])
    if (
        assessment.contract_version != HEALTH_CAPACITY_SPECIALIST_VERSION
        or assessment.snapshot_version != payload["snapshot_version"]
        or assessment.input_hash != payload["input_hash"]
        or not set(assessment.evidence_ids).issubset(allowed_evidence_ids)
        or (
            assessment.status != "ABSTAIN"
            and set(assessment.risk_codes) != expected_risk_codes
        )
        or any(
            not set(assessment.evidence_ids).intersection(risk_evidence[code])
            for code in assessment.risk_codes
        )
    ):
        raise ValueError("health specialist result does not match its input snapshot")
    return assessment


def _health_capacity_specialist_response_schema(
    allowed_evidence_ids: list[str],
    allowed_risk_codes: list[str],
) -> dict[str, object]:
    schema = HealthCapacitySpecialistResult.model_json_schema()
    properties = schema["properties"]
    properties["risk_codes"]["items"]["enum"] = allowed_risk_codes
    properties["evidence_ids"]["items"]["enum"] = allowed_evidence_ids
    return schema


def _completion_details(
    value: str | ProviderCompletion | DeterministicAssessmentCompletion,
) -> tuple[
    str, str | None, str | None, Literal["LIVE", "PROVIDER_FALLBACK", "DETERMINISTIC"],
    MarketUnavailableReason | None,
]:
    if isinstance(value, ProviderCompletion):
        availability = "PROVIDER_FALLBACK" if value.fallback else "LIVE"
        return value.content, value.provider, value.model, availability, None
    if isinstance(value, DeterministicAssessmentCompletion):
        return value.content, None, None, "DETERMINISTIC", value.reason
    if not isinstance(value, str):
        raise ValueError("completion must be text")
    return value, MARKET_PROVIDER, MARKET_MODEL, "LIVE", None


def _routed_completion(
    router: ProviderRouter,
    role: str,
    payload: dict[str, object],
    schema: dict[str, object],
    system_prompt: str,
    validate_response: Callable[[str], object],
    deterministic_fallback: Callable[[], str],
) -> ProviderCompletion | DeterministicAssessmentCompletion:
    model_route = os.environ.get("MODEL_ROUTE")
    context = _ACTIVE_ROUTING_CONTEXT.get()
    try:
        if context is None:
            raise ProviderRoutingError("provider_disabled")
        if (
            role == "health_capacity"
            and os.environ.get("GROQ_ADVISOR_ENABLED", "").strip().lower() != "true"
        ):
            raise ProviderRoutingError("provider_disabled")
        input_version = payload.get("snapshot_version")
        input_hash = payload.get("input_hash")
        if type(input_version) is not int or not isinstance(input_hash, str):
            raise ProviderRoutingError("invalid_response")
        task_id = context.task_id(role, input_version, input_hash)
        request = PlanToolOrAnswerRequest(
            role=role,
            input_version=input_version,
            input_hash=input_hash,
            task_id=task_id,
            allowed_tools=(),
            budget=context.budget,
        )
        completion = router.plan_tool_or_answer(
            request=request,
            payload=payload,
            schema=schema,
            system_prompt=system_prompt,
            model_route=model_route,
            environ=os.environ,
            validate_response=validate_response,
        )
        context.record_provider(role, completion)
        return completion
    except ProviderRoutingError as error:
        try:
            content = deterministic_fallback()
            validate_response(content)
        except Exception:
            raise MarketProviderError("invalid_response") from None
        if context is not None and type(payload.get("snapshot_version")) is int and isinstance(payload.get("input_hash"), str):
            context.record_deterministic(
                role, int(payload["snapshot_version"]), str(payload["input_hash"]), error.reason,
            )
        return DeterministicAssessmentCompletion(content, error.reason)


MARKET_SYSTEM_PROMPT = (
    "You are the Mercado specialist for a synthetic battery-swap simulation. "
    "Use only the supplied server-calculated facts. Return only the requested JSON. "
    "Do not create prices, forecasts, evidence IDs, power values, operational actions, "
    "or a chain of thought. A gross spread is not proof of net profitability. "
    "Choose evidence IDs only from allowed_evidence_ids."
)
SERVICE_SYSTEM_PROMPT = (
    "You are a read-only Service de Trocas risk assessor for a synthetic simulation. "
    "Use only the server-calculated queue, deadline, family compatibility, and dispatchable stock evidence. "
    "Return only the requested JSON. Select only risks supported by the supplied evidence and cite only "
    "allowed_evidence_ids. Do not produce free text, recommendations, operational instructions, customer "
    "or reservation identifiers, or prices. You cannot change or cancel orders, reserve packs, accept delays, "
    "choose kW, dispatch, or commit anything. If evidence is insufficient, abstain."
)
HEALTH_CAPACITY_SPECIALIST_SYSTEM_PROMPT = (
    "You are a read-only health and capacity specialist for a synthetic battery-swap simulation. "
    "Use only the server-calculated synthetic facts, snapshot version/hash, and supplied risk/evidence allowlists. "
    "Return only the requested versioned JSON. Select only risks and evidence IDs from the supplied allowlists. "
    "Do not create identifiers, adjust limits, release quarantine, diagnose batteries or equipment, alter the ledger, "
    "dispatch packs, invoke tools, or request/trigger the Decisor. If evidence is insufficient, return ABSTAIN "
    "with empty risk_codes and evidence_ids. Do not provide chain of thought."
)


class ReservationEvent(StrictRequest):
    type: Literal["reservation.created"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    reservation_id: ReservationId
    family: Literal["X", "Y"]
    due_at: DueAt
    min_energy_kwh: EnergyKwh
    pack_id: Literal["A", "B", "C"] | None = None


class PackAvailabilityEvent(StrictRequest):
    type: Literal["pack.availability_changed"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    pack_id: Literal["A", "B", "C"]
    available: StrictBool


class SwapFulfilledEvent(StrictRequest):
    type: Literal["swap.fulfilled"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    reservation_id: ReservationId
    delivered_pack_id: Literal["A", "B", "C"]
    returned_pack_id: ReservationId
    returned_energy_kwh: EnergyKwh


class ForecastCorrectedEvent(StrictRequest):
    type: Literal["forecast.corrected"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    start_offset: Annotated[StrictInt, Field(ge=0, le=31)]
    buy_prices_brl_per_kwh: list[TariffBrlPerKwh]
    sell_prices_brl_per_kwh: list[TariffBrlPerKwh]

    @model_validator(mode="after")
    def validate_forecast_window(self):
        count = len(self.buy_prices_brl_per_kwh)
        if (count == 0 or count != len(self.sell_prices_brl_per_kwh)
                or self.start_offset + count > HORIZON_STEPS):
            raise ValueError("forecast corrections require paired prices within the next 32 intervals")
        return self


class ReservationWithdrawnEvent(StrictRequest):
    type: Literal["reservation.withdrawn"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    reservation_id: ReservationId


class SiteExportLimitReducedEvent(StrictRequest):
    type: Literal["site.export_limit_reduced"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    site_export_kw: PowerKw


class TelemetryExpiredEvent(StrictRequest):
    type: Literal["telemetry.expired"]
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey


EventRequest = Annotated[
    Union[
        ReservationEvent, PackAvailabilityEvent, SwapFulfilledEvent,
        ForecastCorrectedEvent, ReservationWithdrawnEvent, SiteExportLimitReducedEvent,
        TelemetryExpiredEvent,
    ],
    Field(discriminator="type"),
]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _tariff_at(profile: KnownTariffProfile, state: dict[str, object],
               interval: int) -> tuple[float, float]:
    if not 0 <= interval < len(profile.buy_prices_brl_per_kwh):
        raise ValueError("tariff interval is outside the known profile")
    overrides = state.get("tariff_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("tariff overrides are invalid")
    override = overrides.get(str(interval))
    if override is None:
        return (profile.buy_prices_brl_per_kwh[interval],
                profile.sell_prices_brl_per_kwh[interval])
    if not isinstance(override, dict):
        raise ValueError("tariff override is invalid")
    buy = override.get("buy_price_brl_per_kwh")
    sell = override.get("sell_price_brl_per_kwh")
    if (not isinstance(buy, (int, float)) or isinstance(buy, bool)
            or not math.isfinite(buy) or not isinstance(sell, (int, float))
            or isinstance(sell, bool) or not math.isfinite(sell)):
        raise ValueError("tariff overrides must be finite numbers")
    return float(buy), float(sell)


def _market_assessment_input(row: sqlite3.Row) -> tuple[dict[str, object], list[str], bool]:
    state = json.loads(row["state_json"])
    cursor = state.get("cursor")
    if not isinstance(cursor, int):
        cursor = len(state["ledger"])
    available = cursor < REPLAY_INTERVALS
    buy, sell = _tariff_at(APPENDIX_A_MPC_PROFILE, state, cursor) if available else (None, None)
    evidence: list[dict[str, object]] = [
        {"id": "market.cursor", "value": cursor, "unit": "interval"},
        {"id": "market.tariff_profile", "value": APPENDIX_A_MPC_PROFILE.version},
        {"id": "market.price_scope", "value": "current interval only; no forward price signal supplied"},
    ]
    if available:
        evidence.extend([
            {"id": "market.current_buy_tariff", "value": buy, "unit": "BRL/kWh"},
            {"id": "market.current_sell_tariff", "value": sell, "unit": "BRL/kWh"},
            {"id": "market.current_gross_spread", "value": sell - buy, "unit": "BRL/kWh"},
        ])
    allowed_evidence_ids = [item["id"] for item in evidence]
    core = {
        "contract_version": MARKET_ASSESSMENT_VERSION,
        "snapshot_version": row["snapshot_version"],
        "facts": {
            "cursor": cursor,
            "tariff_profile_version": APPENDIX_A_MPC_PROFILE.version,
            "current_buy_tariff_brl_per_kwh": buy,
            "current_sell_tariff_brl_per_kwh": sell,
            "current_gross_spread_brl_per_kwh": sell - buy if available else None,
            "price_scope": "current interval only; no forward price signal supplied",
        },
        "evidence": evidence,
        "allowed_evidence_ids": allowed_evidence_ids,
    }
    digest = hashlib.sha256(_json(core).encode("utf-8")).hexdigest()
    return {**core, "input_hash": digest}, allowed_evidence_ids, available


def _market_risk_evidence(payload: dict[str, object]) -> dict[str, set[str]]:
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        raise ValueError("market assessment facts are missing")
    spread = facts.get("current_gross_spread_brl_per_kwh")
    if type(spread) not in (int, float) or not math.isfinite(float(spread)):
        raise ValueError("market assessment spread is invalid")
    if facts.get("price_scope") != "current interval only; no forward price signal supplied":
        raise ValueError("market assessment price scope is invalid")

    risk_evidence: dict[str, set[str]] = {}
    if spread > 0:
        risk_evidence["GROSS_SPREAD_POSITIVE"] = {"market.current_gross_spread"}
    elif spread < 0:
        risk_evidence["GROSS_SPREAD_NEGATIVE"] = {"market.current_gross_spread"}
    risk_evidence["NO_FUTURE_PRICE_SIGNAL"] = {"market.price_scope"}
    return risk_evidence


def _market_response_schema(
    allowed_evidence_ids: list[str], allowed_risk_codes: list[str],
) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "contract_version": {"type": "string", "enum": [MARKET_ASSESSMENT_VERSION]},
            "snapshot_version": {"type": "integer"},
            "input_hash": {"type": "string"},
            "status": {"type": "string", "enum": ["OK", "DEGRADED", "ABSTAIN"]},
            "summary": {"type": "string"},
            "risk_codes": {"type": "array", "items": {"type": "string", "enum": allowed_risk_codes}},
            "evidence_ids": {"type": "array", "items": {"type": "string", "enum": allowed_evidence_ids}},
        },
        "required": [
            "contract_version", "snapshot_version", "input_hash", "status",
            "summary", "risk_codes", "evidence_ids",
        ],
        "additionalProperties": False,
    }


def _unavailable_market_assessment(payload: dict[str, object], reason: str) -> dict[str, object]:
    abstention = MarketAssessmentResponse(
        contract_version=MARKET_ASSESSMENT_VERSION,
        snapshot_version=payload["snapshot_version"],
        input_hash=payload["input_hash"],
        status="ABSTAIN",
        summary="No validated market assessment is available.",
        risk_codes=[],
        evidence_ids=[],
        availability="UNAVAILABLE",
        provider=None,
        model=None,
        unavailable_reason=reason,
    )
    return abstention.model_dump()


def _deterministic_market_assessment(
    payload: dict[str, object],
    allowed_evidence_ids: list[str],
    risk_evidence: dict[str, set[str]],
) -> str:
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        raise ValueError("market fallback facts are missing")
    spread = facts.get("current_gross_spread_brl_per_kwh")
    if not isinstance(spread, (int, float)) or not math.isfinite(float(spread)):
        raise ValueError("market fallback spread is invalid")
    if spread > 0:
        summary = "Current gross spread is positive; net profitability is unassessed."
    elif spread < 0:
        summary = "Current gross spread is negative; net profitability is unassessed."
    else:
        summary = "Current gross spread is neutral; net profitability is unassessed."
    if "market.current_gross_spread" not in allowed_evidence_ids:
        raise ValueError("market fallback spread evidence is missing")
    risk_codes = [code for code in MARKET_RISK_CODES if code in risk_evidence]
    selected_evidence = {
        evidence_id for code in risk_codes for evidence_id in risk_evidence[code]
    }
    selected_evidence.update({"market.current_gross_spread", "market.tariff_profile"})
    evidence_ids = [evidence_id for evidence_id in allowed_evidence_ids if evidence_id in selected_evidence]
    assessment = MarketAssessment(
        contract_version=MARKET_ASSESSMENT_VERSION,
        snapshot_version=payload["snapshot_version"],
        input_hash=payload["input_hash"],
        status="DEGRADED" if risk_codes else "OK",
        summary=summary,
        risk_codes=risk_codes,
        evidence_ids=evidence_ids,
    )
    return _json(assessment.model_dump())


def _virtual_time(profile: KnownTariffProfile, cursor: int) -> str:
    start = datetime.fromisoformat(profile.start_at.replace("Z", "+00:00"))
    return (start + timedelta(minutes=cursor * profile.interval_minutes)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _simulation_from_state(state: dict[str, object], version: int = 0,
                           cursor: int = 0) -> Simulation:
    settings = dict(state["settings"])  # type: ignore[arg-type]
    if cursor < len(APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh):
        buy, sell = _tariff_at(APPENDIX_A_MPC_PROFILE, state, cursor)
        settings["buy_price_brl_per_kwh"] = buy
        settings["sell_price_brl_per_kwh"] = sell
    simulation = Simulation(
        packs=tuple(Pack(**pack) for pack in state["packs"]),  # type: ignore[arg-type]
        reservations=tuple(Reservation(**item) for item in state["reservations"]),  # type: ignore[arg-type]
        swap_ledger=tuple(
            SwapLedgerEntry(**item) for item in state.get("swap_ledger", [])
        ),  # type: ignore[arg-type]
        **settings,
    )
    telemetry_expired = state.get("telemetry_expired", False)
    if type(telemetry_expired) is not bool:
        raise ValueError("persisted telemetry status is invalid")
    simulation.telemetry_expired = telemetry_expired
    simulation.version = version
    return simulation


def _state_from_simulation(simulation: Simulation,
                           prior_ledger: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "packs": [asdict(pack) for pack in simulation.packs.values()],
        "reservations": [asdict(item) for item in simulation.reservations],
        "ledger": [*(prior_ledger or []), *[asdict(item) for item in simulation.ledger]],
        "swap_ledger": [asdict(item) for item in simulation.swap_ledger],
        "telemetry_expired": simulation.telemetry_expired,
        "settings": {
            "step_hours": simulation.step_hours,
            "site_export_kw": simulation.site_export_kw,
            "sell_price_brl_per_kwh": simulation.sell_price_brl_per_kwh,
            "export_fee_brl_per_kwh": simulation.export_fee_brl_per_kwh,
            "wear_brl_per_dc_kwh": simulation.wear_brl_per_dc_kwh,
            "site_import_kw": simulation.site_import_kw,
            "buy_price_brl_per_kwh": simulation.buy_price_brl_per_kwh,
        },
    }


def _initial_state() -> dict[str, object]:
    state = _state_from_simulation(appendix_a())
    state["cursor"] = 0
    state["event_count"] = 0
    state["execution_strategy"] = BASELINE_STRATEGY
    state["tariff_profile_version"] = APPENDIX_A_MPC_PROFILE.version
    state["tariff_overrides"] = {}
    state["settings"]["buy_price_brl_per_kwh"] = APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh[0]  # type: ignore[index]
    state["settings"]["sell_price_brl_per_kwh"] = APPENDIX_A_MPC_PROFILE.sell_prices_brl_per_kwh[0]  # type: ignore[index]
    return state


def _deadline_cursor(due_at: str, profile: KnownTariffProfile) -> int:
    start_at = datetime.fromisoformat(profile.start_at.replace("Z", "+00:00"))
    start_hour, start_minute = start_at.hour, start_at.minute
    due_hour, due_minute = map(int, due_at.split(":"))
    start = start_hour * 60 + start_minute
    due = due_hour * 60 + due_minute
    offset = (due - start) % (24 * 60)
    if offset % profile.interval_minutes:
        raise ValueError("reservation deadline must align with a complete replay interval")
    return offset // profile.interval_minutes


def _service_assessment_input(
    row: sqlite3.Row,
) -> tuple[dict[str, object], list[str], dict[str, set[str]]]:
    state = json.loads(row["state_json"])
    cursor = state.get("cursor")
    if type(cursor) is not int:
        cursor = len(state["ledger"])
    simulation = _simulation_from_state(state, row["snapshot_version"], cursor)
    reservations = sorted(
        simulation.reservations,
        key=lambda item: (
            _deadline_cursor(item.due_at, APPENDIX_A_MPC_PROFILE),
            item.family,
            item.min_energy_kwh,
        ),
    )
    families = sorted(
        {pack.family for pack in simulation.packs.values()}
        | {item.family for item in reservations}
    )
    dispatchable_by_family = {
        family: [
            pack for pack in simulation.packs.values()
            if pack.family == family and pack.available and not pack.quarantined
        ]
        for family in families
    }

    evidence: list[dict[str, object]] = [{
        "id": "service.queue.summary",
        "cursor": cursor,
        "active_queue_count": len(reservations),
    }]
    inventory_evidence_ids: dict[str, str] = {}
    for family in families:
        evidence_id = f"service.inventory.family_{family}"
        inventory_evidence_ids[family] = evidence_id
        evidence.append({
            "id": evidence_id,
            "family": family,
            "dispatchable_pack_count": len(dispatchable_by_family[family]),
        })

    queue_evidence: list[dict[str, object]] = []
    queue_evidence_by_family: dict[str, list[str]] = {family: [] for family in families}
    deadline_remaining: list[tuple[int, str, str]] = []
    for index, reservation in enumerate(reservations, start=1):
        evidence_id = f"service.queue.slot_{index}"
        other_assigned = {
            item.pack_id for item in reservations
            if item is not reservation and item.pack_id is not None
        }
        candidates = [
            pack for pack in dispatchable_by_family.get(reservation.family, [])
            if pack.id not in other_assigned
        ]
        deadline_in_intervals = (
            _deadline_cursor(reservation.due_at, APPENDIX_A_MPC_PROFILE) - cursor
        )
        assigned_pack = (
            simulation.packs.get(reservation.pack_id)
            if reservation.pack_id is not None else None
        )
        queue_evidence_by_family.setdefault(reservation.family, []).append(evidence_id)
        deadline_remaining.append((deadline_in_intervals, reservation.family, evidence_id))
        queue_evidence.append({
            "id": evidence_id,
            "family": reservation.family,
            "deadline_in_intervals": deadline_in_intervals,
            "assigned_pack_eligible": bool(
                assigned_pack
                and assigned_pack.available
                and not assigned_pack.quarantined
                and assigned_pack.family == reservation.family
                and assigned_pack.energy_kwh >= reservation.min_energy_kwh
            ),
            "compatible_dispatchable_count": len(candidates),
            "energy_eligible_dispatchable_count": sum(
                pack.energy_kwh >= reservation.min_energy_kwh for pack in candidates
            ),
        })
    evidence.extend(queue_evidence)

    risk_evidence: dict[str, set[str]] = {
        "DEADLINE_PASSED": set(),
        "DEADLINE_AT_RISK": set(),
        "FAMILY_COMPATIBILITY_GAP": set(),
        "DISPATCHABLE_STOCK_SHORTFALL": set(),
    }
    for deadline_in_intervals, family, evidence_id in deadline_remaining:
        if deadline_in_intervals < 0:
            risk_evidence["DEADLINE_PASSED"].add(evidence_id)
        elif deadline_in_intervals <= 1:
            risk_evidence["DEADLINE_AT_RISK"].add(evidence_id)
        if not dispatchable_by_family.get(family):
            risk_evidence["FAMILY_COMPATIBILITY_GAP"].update(
                {evidence_id, inventory_evidence_ids[family]}
            )

    reservations_by_family = {
        family: [item for item in reservations if item.family == family]
        for family in families
    }
    for family, family_reservations in reservations_by_family.items():
        if not family_reservations:
            continue
        family_dispatchable = dispatchable_by_family[family]
        assigned = [item for item in family_reservations if item.pack_id is not None]
        assigned_ids = {item.pack_id for item in assigned}
        serviceable = sum(
            (pack := simulation.packs.get(item.pack_id)) is not None
            and pack.available
            and not pack.quarantined
            and pack.family == item.family
            and pack.energy_kwh >= item.min_energy_kwh
            for item in assigned
        )
        free_packs = sorted(
            (pack for pack in family_dispatchable if pack.id not in assigned_ids),
            key=lambda pack: pack.energy_kwh,
        )
        unassigned = sorted(
            (item for item in family_reservations if item.pack_id is None),
            key=lambda item: item.min_energy_kwh,
            reverse=True,
        )
        for item in unassigned:
            match_index = next(
                (index for index, pack in enumerate(free_packs)
                 if pack.energy_kwh >= item.min_energy_kwh),
                None,
            )
            if match_index is not None:
                serviceable += 1
                free_packs.pop(match_index)
        if serviceable < len(family_reservations) and family_dispatchable:
            risk_evidence["DISPATCHABLE_STOCK_SHORTFALL"].add(
                inventory_evidence_ids[family]
            )
            risk_evidence["DISPATCHABLE_STOCK_SHORTFALL"].update(
                queue_evidence_by_family.get(family, [])
            )

    allowed_risk_codes = [
        code for code in SERVICE_RISK_CODES if risk_evidence[code]
    ]
    allowed_evidence_ids = [str(item["id"]) for item in evidence]
    core: dict[str, object] = {
        "contract_version": SERVICE_ASSESSMENT_VERSION,
        "snapshot_version": row["snapshot_version"],
        "evidence": evidence,
        "allowed_evidence_ids": allowed_evidence_ids,
        "allowed_risk_codes": allowed_risk_codes,
    }
    digest = hashlib.sha256(_json(core).encode("utf-8")).hexdigest()
    return {**core, "input_hash": digest}, allowed_evidence_ids, risk_evidence


def _service_response_schema(allowed_evidence_ids: list[str]) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "contract_version": {"type": "string", "enum": [SERVICE_ASSESSMENT_VERSION]},
            "snapshot_version": {"type": "integer"},
            "input_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "status": {"type": "string", "enum": ["OK", "DEGRADED", "ABSTAIN"]},
            "risk_codes": {"type": "array", "items": {"type": "string", "enum": SERVICE_RISK_CODES}},
            "evidence_ids": {"type": "array", "items": {"type": "string", "enum": allowed_evidence_ids}},
        },
        "required": [
            "contract_version", "snapshot_version", "input_hash", "status",
            "risk_codes", "evidence_ids",
        ],
        "additionalProperties": False,
    }


def _unavailable_service_assessment(
    payload: dict[str, object], reason: str,
) -> dict[str, object]:
    return ServiceAssessmentResponse(
        contract_version=SERVICE_ASSESSMENT_VERSION,
        snapshot_version=payload["snapshot_version"],
        input_hash=payload["input_hash"],
        status="ABSTAIN",
        risk_codes=[],
        evidence_ids=[],
        availability="UNAVAILABLE",
        provider=None,
        model=None,
        unavailable_reason=reason,
    ).model_dump()


def _deterministic_service_assessment(
    payload: dict[str, object],
    allowed_evidence_ids: list[str],
    risk_evidence: dict[str, set[str]],
) -> str:
    risk_codes = list(payload["allowed_risk_codes"])
    selected_evidence = {
        evidence_id for code in risk_codes for evidence_id in risk_evidence[code]
    }
    if not risk_codes:
        selected_evidence.add("service.queue.summary")
    evidence_ids = [evidence_id for evidence_id in allowed_evidence_ids if evidence_id in selected_evidence]
    assessment = ServiceAssessment(
        contract_version=SERVICE_ASSESSMENT_VERSION,
        snapshot_version=payload["snapshot_version"],
        input_hash=payload["input_hash"],
        status="DEGRADED" if risk_codes else "OK",
        risk_codes=risk_codes,
        evidence_ids=evidence_ids,
    )
    return _json(assessment.model_dump())


def _health_capacity_assessment_input(
    row: sqlite3.Row,
) -> tuple[dict[str, object], list[str], dict[str, set[str]]]:
    state = json.loads(row["state_json"])
    ledger = state.get("ledger")
    if not isinstance(ledger, list):
        raise ValueError("synthetic ledger is unavailable")
    cursor = state.get("cursor")
    if cursor is None:
        cursor = len(ledger)
    elif type(cursor) is not int or cursor < 0:
        raise ValueError("synthetic cursor is invalid")
    simulation = _simulation_from_state(state, row["snapshot_version"], cursor)
    throughput_by_pack = {pack_id: 0.0 for pack_id in simulation.packs}
    for entry in ledger:
        if not isinstance(entry, dict):
            raise ValueError("synthetic ledger entry is invalid")
        for allocations_key, amount_key in (
            ("allocations", "energy_removed_kwh"),
            ("charge_allocations", "energy_added_kwh"),
        ):
            allocations = entry.get(allocations_key)
            if not isinstance(allocations, list):
                raise ValueError("synthetic ledger allocations are invalid")
            for allocation in allocations:
                if not isinstance(allocation, dict):
                    raise ValueError("synthetic pack allocation is invalid")
                pack_id = allocation.get("pack_id")
                amount = allocation.get(amount_key)
                if pack_id not in throughput_by_pack:
                    continue
                if type(amount) not in (int, float) or not math.isfinite(float(amount)) or amount < 0:
                    raise ValueError("synthetic throughput is invalid")
                throughput_by_pack[pack_id] += float(amount)

    evidence: list[dict[str, object]] = []
    packs: list[dict[str, object]] = []
    risk_evidence: dict[str, set[str]] = {
        code: set() for code in HEALTH_CAPACITY_RISK_CODES
    }
    for pack in sorted(simulation.packs.values(), key=lambda item: item.id):
        availability_status = (
            "QUARANTINED" if pack.quarantined
            else "AVAILABLE" if pack.available
            else "UNAVAILABLE"
        )
        energy_above_reserve = round(max(0.0, pack.energy_kwh - pack.min_residual_kwh), 9)
        export_headroom = round(
            energy_above_reserve
            if pack.available and not pack.quarantined and pack.max_export_kw > 0
            else 0.0,
            9,
        )
        throughput_proxy = round(throughput_by_pack[pack.id], 9)
        evidence_pack_id = (
            pack.id if re.fullmatch(r"[A-Za-z0-9_-]{1,24}", pack.id)
            else hashlib.sha256(pack.id.encode("utf-8")).hexdigest()[:16]
        )
        state_evidence_id = f"health.pack.{evidence_pack_id}.state"
        capacity_evidence_id = f"health.pack.{evidence_pack_id}.capacity"
        throughput_evidence_id = f"health.pack.{evidence_pack_id}.throughput"
        pack_evidence_ids = [state_evidence_id, capacity_evidence_id, throughput_evidence_id]
        pack_fact: dict[str, object] = {
            "pack_id": pack.id,
            "availability_status": availability_status,
            "energy_kwh": round(pack.energy_kwh, 9),
            "maximum_stored_energy_kwh": (
                round(pack.max_energy_kwh, 9) if pack.max_energy_kwh is not None else None
            ),
            "minimum_reserve_kwh": round(pack.min_residual_kwh, 9),
            "energy_above_reserve_kwh": energy_above_reserve,
            "export_headroom_kwh": export_headroom,
            "configured_charge_limit_kw": round(pack.max_charge_kw, 9),
            "configured_export_limit_kw": round(pack.max_export_kw, 9),
            "throughput_proxy_kwh": throughput_proxy,
            "evidence_ids": pack_evidence_ids,
        }
        packs.append(pack_fact)
        evidence.extend([
            {
                "id": state_evidence_id,
                "availability_status": availability_status,
                "source": "synthetic simulation state",
            },
            {
                "id": capacity_evidence_id,
                "energy_kwh": pack_fact["energy_kwh"],
                "maximum_stored_energy_kwh": pack_fact["maximum_stored_energy_kwh"],
                "minimum_reserve_kwh": pack_fact["minimum_reserve_kwh"],
                "energy_above_reserve_kwh": energy_above_reserve,
                "export_headroom_kwh": export_headroom,
                "configured_charge_limit_kw": pack_fact["configured_charge_limit_kw"],
                "configured_export_limit_kw": pack_fact["configured_export_limit_kw"],
                "source": "synthetic simulation state",
            },
            {
                "id": throughput_evidence_id,
                "throughput_proxy_kwh": throughput_proxy,
                "method": "cumulative pack-side energy added by charging plus energy removed by export",
                "source": "synthetic simulation ledger",
            },
        ])
        if availability_status == "QUARANTINED":
            risk_evidence["PACK_QUARANTINED"].add(state_evidence_id)
        elif availability_status == "UNAVAILABLE":
            risk_evidence["PACK_UNAVAILABLE"].add(state_evidence_id)
        elif pack.max_export_kw > 0 and export_headroom <= 0:
            risk_evidence["NO_EXPORT_HEADROOM"].add(capacity_evidence_id)

    core: dict[str, object] = {
        "contract_version": HEALTH_CAPACITY_ASSESSMENT_VERSION,
        "snapshot_version": row["snapshot_version"],
        "cursor": cursor,
        "wear_proxy_method": "CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH",
        "packs": packs,
        "evidence": evidence,
    }
    digest = hashlib.sha256(_json(core).encode("utf-8")).hexdigest()
    allowed_evidence_ids = [str(item["id"]) for item in evidence]
    allowed_risk_codes = [
        code for code in HEALTH_CAPACITY_RISK_CODES if risk_evidence[code]
    ]
    return {
        **core,
        "input_hash": digest,
        "allowed_evidence_ids": allowed_evidence_ids,
        "allowed_risk_codes": allowed_risk_codes,
    }, allowed_evidence_ids, risk_evidence


def _health_capacity_input_hash(payload: dict[str, object]) -> str:
    core = {
        key: payload[key]
        for key in (
            "contract_version", "snapshot_version", "cursor", "wear_proxy_method", "packs", "evidence",
        )
    }
    return hashlib.sha256(_json(core).encode("utf-8")).hexdigest()


EVALUATION_ROLES: tuple[EvaluationRole, ...] = (
    "market", "service", "health_capacity", "decision",
)


def _evaluation_round_input_hash(run_id: str, row: sqlite3.Row) -> str:
    core = {
        "contract_version": "evaluation-round.v1",
        "run_id": run_id,
        "scenario_id": row["scenario_id"],
        "scenario_version": row["scenario_version"],
        "snapshot_version": int(row["snapshot_version"]),
        "state": json.loads(row["state_json"]),
    }
    return hashlib.sha256(_json(core).encode("utf-8")).hexdigest()


def _evaluation_role_context(row: sqlite3.Row, role: EvaluationRole) -> tuple[str, set[str]]:
    if role == "market":
        payload, allowed_evidence_ids, _ = _market_assessment_input(row)
    elif role == "service":
        payload, allowed_evidence_ids, _ = _service_assessment_input(row)
    elif role == "health_capacity":
        payload, allowed_evidence_ids, _ = _health_capacity_assessment_input(row)
    elif role == "decision":
        return _evaluation_round_input_hash(str(row["run_id"]), row), {"decision.snapshot.version"}
    else:
        raise ValueError("unknown evaluation role")
    return str(payload["input_hash"]), set(allowed_evidence_ids)


def _evaluate_round_role(
    role: EvaluationRole,
    run_id: uuid.UUID,
    handlers: dict[EvaluationRole, Callable[[uuid.UUID], dict[str, object]]],
) -> dict[str, object]:
    return handlers[role](run_id)


def _claim_evaluation_role(
    connection,
    round_id: str,
    role: EvaluationRole,
    role_input_hash: str | None,
) -> tuple[int, str] | None:
    """Atomically lease one unfinished role and advance its fencing token."""
    worker_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    if getattr(connection, "dialect", "sqlite") == "postgres":
        lease_expression = "clock_timestamp() + (? * INTERVAL '1 second')"
        expired_expression = "lease_until IS NULL OR lease_until <= clock_timestamp()"
        parameters = (
            role_input_hash, EVALUATION_ROLE_LEASE_SECONDS,
            worker_id, now, round_id, role,
        )
    else:
        lease_expression = "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', ?)"
        expired_expression = "lease_until IS NULL OR julianday(lease_until) <= julianday('now')"
        parameters = (
            role_input_hash, f"+{EVALUATION_ROLE_LEASE_SECONDS} seconds",
            worker_id, now, round_id, role,
        )
    statement = (
        "UPDATE evaluation_briefs SET role_input_hash = ?, "
        f"lease_until = {lease_expression}, "
        "attempt = attempt + 1, fencing_token = fencing_token + 1, worker_id = ?, "
        "status = 'running', brief_json = NULL, failure_code = NULL, updated_at = ? "
        "WHERE round_id = ? AND role = ? AND (status IN ('pending', 'retry') OR "
        f"(status = 'running' AND ({expired_expression})))"
    )
    changed = connection.execute(statement, parameters).rowcount
    if changed != 1:
        return None
    claim = connection.execute(
        "SELECT fencing_token FROM evaluation_briefs WHERE round_id = ? AND role = ? AND worker_id = ?",
        (round_id, role, worker_id),
    ).fetchone()
    if claim is None:
        return None
    return int(claim["fencing_token"]), worker_id


def _save_evaluation_role_claim(
    connection,
    round_id: str,
    role: EvaluationRole,
    fencing_token: int,
    worker_id: str,
    *,
    status: Literal["completed", "retry", "stale"],
    brief_json: str | None,
    failure_code: str | None,
) -> bool:
    """Persist a role result only while its lease and fencing token are current."""
    now = datetime.now(timezone.utc).isoformat()
    if getattr(connection, "dialect", "sqlite") == "postgres":
        lease_condition = "lease_until > clock_timestamp()"
    else:
        lease_condition = "julianday(lease_until) > julianday('now')"
    changed = connection.execute(
        "UPDATE evaluation_briefs SET status = ?, brief_json = ?, failure_code = ?, "
        "lease_until = NULL, worker_id = NULL, updated_at = ? "
        "WHERE round_id = ? AND role = ? AND status = 'running' AND fencing_token = ? "
        f"AND worker_id = ? AND {lease_condition}",
        (status, brief_json, failure_code, now, round_id, role, fencing_token, worker_id),
    ).rowcount
    return changed == 1


def _build_health_capacity_assessment(payload: dict[str, object]) -> dict[str, object]:
    packs = payload["packs"]
    observations = [
        {
            key: fact[key]
            for key in (
                "pack_id", "availability_status", "energy_kwh", "maximum_stored_energy_kwh",
                "minimum_reserve_kwh", "energy_above_reserve_kwh", "export_headroom_kwh",
                "configured_charge_limit_kw", "configured_export_limit_kw", "throughput_proxy_kwh",
                "evidence_ids",
            )
        }
        for fact in packs
    ]
    recommendations: list[dict[str, object]] = []
    for fact in packs:
        status = fact["availability_status"]
        if status == "QUARANTINED":
            recommendations.append({
                "pack_id": fact["pack_id"], "code": "KEEP_QUARANTINED",
                "evidence_ids": [fact["evidence_ids"][0]],
            })
        elif status == "UNAVAILABLE":
            recommendations.append({
                "pack_id": fact["pack_id"], "code": "KEEP_UNAVAILABLE",
                "evidence_ids": [fact["evidence_ids"][0]],
            })
        elif fact["configured_export_limit_kw"] > 0 and fact["export_headroom_kwh"] <= 0:
            recommendations.append({
                "pack_id": fact["pack_id"], "code": "REDUCE_EXPORT_TO_ZERO",
                "evidence_ids": [fact["evidence_ids"][1]],
            })
    risk_codes = list(payload["allowed_risk_codes"])
    evidence_ids = sorted({
        evidence_id for fact in packs for evidence_id in fact["evidence_ids"]
    })
    return {
        "contract_version": HEALTH_CAPACITY_ASSESSMENT_VERSION,
        "snapshot_version": payload["snapshot_version"],
        "input_hash": payload["input_hash"],
        "status": "DEGRADED" if risk_codes else "OK",
        "risk_codes": risk_codes,
        "evidence_ids": evidence_ids,
        "observations": observations,
        "recommendations": recommendations,
        "wear_proxy_method": payload["wear_proxy_method"],
        "source": "LOCAL_SYNTHETIC_RULES",
        "abstain_reason": None,
    }


def _build_health_capacity_specialist_fallback(payload: dict[str, object]) -> str:
    local = _build_health_capacity_assessment(payload)
    return _json({
        "contract_version": HEALTH_CAPACITY_SPECIALIST_VERSION,
        "snapshot_version": payload["snapshot_version"],
        "input_hash": payload["input_hash"],
        "status": local["status"],
        "risk_codes": local["risk_codes"],
        "evidence_ids": local["evidence_ids"],
    })


def _abstain_health_capacity_assessment(
    snapshot_version: int,
    reason: Literal["INVALID_SNAPSHOT", "INVALID_RESPONSE", "SNAPSHOT_CHANGED"],
    input_hash: str | None = None,
) -> dict[str, object]:
    digest = input_hash or hashlib.sha256(_json({
        "contract_version": HEALTH_CAPACITY_ASSESSMENT_VERSION,
        "snapshot_version": snapshot_version,
        "abstain_reason": reason,
    }).encode("utf-8")).hexdigest()
    return HealthCapacityAssessmentResponse(
        contract_version=HEALTH_CAPACITY_ASSESSMENT_VERSION,
        snapshot_version=snapshot_version,
        input_hash=digest,
        status="ABSTAIN",
        risk_codes=[],
        evidence_ids=[],
        observations=[],
        recommendations=[],
        wear_proxy_method="CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH",
        source="LOCAL_SYNTHETIC_RULES",
        abstain_reason=reason,
    ).model_dump()


def _deadline_step(due_at: str, profile: KnownTariffProfile, cursor: int) -> int:
    remaining = (_deadline_cursor(due_at, profile) - cursor) * profile.interval_minutes
    if remaining <= 0:
        return 0
    step = remaining // profile.interval_minutes
    if step > HORIZON_STEPS:
        raise ValueError("reservation deadline falls outside the current MPC horizon")
    return step


def _mpc_input(simulation: Simulation, version: int, profile: KnownTariffProfile,
               cursor: int, state: dict[str, object] | None = None) -> MPCInput:
    reservations = []
    for item in simulation.reservations:
        if item.pack_id is None:
            raise ValueError("MPC requires every firm reservation to have an assigned pack")
        due_step = _deadline_step(item.due_at, profile, cursor)
        if due_step == 0:
            if simulation.packs[item.pack_id].energy_kwh < item.min_energy_kwh:
                raise ValueError("reservation deadline passed with an outstanding energy shortfall")
            due_step = 1
        reservations.append(FirmReservation(
            item.id, item.family, item.pack_id, due_step,
            item.min_energy_kwh,
        ))
    run_state = state or {}
    tariffs = tuple(_tariff_at(profile, run_state, index)
                    for index in range(cursor, cursor + HORIZON_STEPS))
    return MPCInput(
        version=version,
        packs=tuple(pack for pack in simulation.packs.values() if not pack.quarantined),
        reservations=tuple(reservations),
        site_import_kw=simulation.site_import_kw,
        site_export_kw=simulation.effective_site_export_kw,
        known_buy_prices_brl_per_kwh=tuple(item[0] for item in tariffs),
        known_sell_prices_brl_per_kwh=tuple(item[1] for item in tariffs),
        export_fee_brl_per_kwh=simulation.export_fee_brl_per_kwh,
        wear_brl_per_dc_kwh=simulation.wear_brl_per_dc_kwh,
    )


def _candidate_from_json(value: object) -> MPCPlan:
    try:
        if not isinstance(value, dict):
            raise TypeError("candidate must be an object")
        if value.get("contract_version") == "mpc-candidate.v2":
            criterion_id = value.get("criterion_id")
            if criterion_id not in {"SERVICE_CONSERVATIVE", "ADJUSTED_MARGIN"}:
                raise TypeError("candidate criterion is invalid")
            value = value["plan"]
            if not isinstance(value, dict):
                raise TypeError("candidate plan must be an object")
        action = value["action"]
        if not isinstance(action, dict):
            raise TypeError("candidate action must be an object")
        return MPCPlan(
            input_version=value["input_version"],
            input_hash=value["input_hash"],
            action=StepAction(
                packs=tuple(PackPower(**item) for item in action["packs"]),
                import_kw=action["import_kw"],
                export_kw=action["export_kw"],
            ),
            action_economics=Economics(**value["action_economics"]),
            horizon_economics=Economics(**value["horizon_economics"]),
            reservations=tuple(ReserveStatus(**item) for item in value["reservations"]),
            hold_reserves_feasible=value["hold_reserves_feasible"],
            solver=value["solver"],
            scipy_version=value["scipy_version"],
            highs_version=value["highs_version"],
            solver_status=value.get("solver_status", "OPTIMAL"),
            solver_solve_elapsed_ms=tuple(value.get("solver_solve_elapsed_ms", ())),
            solver_time_limit_ms=value.get("solver_time_limit_ms", SOLVER_TIME_LIMIT_MS),
            solver_message="HiGHS optimal status verified.",
        )
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidPlan("stored candidate is malformed") from error


def _decision_candidate_set_hash(
    candidate_set_id: str,
    snapshot_version: int,
    digest: str,
    candidate_ids: list[str],
    candidate_hashes: dict[str, str],
) -> str:
    payload = {
        "contract_version": DECISION_CANDIDATE_SET_VERSION,
        "candidate_set_id": candidate_set_id,
        "snapshot_version": snapshot_version,
        "input_hash": digest,
        "candidate_ids": sorted(candidate_ids),
        "candidate_hashes": {key: candidate_hashes[key] for key in sorted(candidate_hashes)},
    }
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _candidate_digest(value: object) -> str:
    canonical = value if isinstance(value, str) else _json(value)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _decision_action(plan: MPCPlan) -> DecisionAction:
    if plan.action.import_kw > 1e-9:
        return "BUY"
    if plan.action.export_kw > 1e-9:
        return "SELL"
    return "HOLD"


def _decision_mode_changes(state: dict[str, object], plan: MPCPlan) -> int:
    previous_modes: dict[str, str] = {}
    previous_site_mode = "HOLD"
    ledger = state.get("ledger")
    if isinstance(ledger, list) and ledger and isinstance(ledger[-1], dict):
        previous = ledger[-1]
        for allocation in previous.get("charge_allocations", []):
            if isinstance(allocation, dict) and isinstance(allocation.get("pack_id"), str):
                previous_modes[allocation["pack_id"]] = "BUY"
        for allocation in previous.get("allocations", []):
            if isinstance(allocation, dict) and isinstance(allocation.get("pack_id"), str):
                previous_modes[allocation["pack_id"]] = "SELL"
        previous_site_mode = {
            "charge": "BUY", "export": "SELL", "hold": "HOLD",
        }.get(str(previous.get("mode")), "HOLD")

    changes = sum(
        1 for item in plan.action.packs
        if ("BUY" if item.charge_kw > 1e-9 else
            "SELL" if item.discharge_kw > 1e-9 else "HOLD")
        != previous_modes.get(item.pack_id, "HOLD")
    )
    return changes + int(_decision_action(plan) != previous_site_mode)


def _decision_candidate_quality(item: dict[str, object]) -> tuple:
    return (
        item["service_profile"],
        round(float(item["margin"]), 12),
        -round(float(item["cycling_kwh"]), 12),
        -int(item["mode_changes"]),
    )


def _select_decision_candidate(candidates: list[dict[str, object]]) -> dict[str, object]:
    if not candidates:
        raise ValueError("at least one feasible candidate is required")
    best_quality = max(_decision_candidate_quality(item) for item in candidates)
    # Candidate order is the stable planner order; random candidate IDs must not
    # decide a quote when all service and economic criteria tie.
    return next(item for item in candidates if _decision_candidate_quality(item) == best_quality)


def _decision_abstain(
    snapshot_version: int,
    fallback_code: DecisionFallbackCode,
    reason_code: DecisionReasonCode,
    *,
    input_digest: str | None = None,
    evidence: list[dict[str, object]] | None = None,
    candidate_count: int = 0,
    candidate_set_id: str | None = None,
    candidate_ids: list[str] | None = None,
    candidate_set_hash: str | None = None,
) -> dict[str, object]:
    emitted_ids = candidate_ids or []
    return DecisionAgentResponse(
        contract_version=DECISION_AGENT_VERSION,
        source=DECISION_AGENT_SOURCE,
        snapshot_version=snapshot_version,
        input_hash=input_digest,
        candidate_set_id=candidate_set_id,
        candidate_ids=emitted_ids,
        candidate_set_hash=candidate_set_hash,
        candidate_hash=None,
        decision_id=None,
        candidate_id=None,
        candidate_count=len(emitted_ids) if candidate_set_id is not None else 0,
        status="ABSTAIN",
        decision="ABSTAIN",
        recommended_action=None,
        preview_only=True,
        reason_codes=[reason_code],
        evidence=[DecisionEvidence.model_validate(item) for item in (evidence or [])],
        fallback_code=fallback_code,
    ).model_dump()


def _preview_mpc_action(simulation: Simulation, action: StepAction) -> Preview:
    powers = {item.pack_id: item for item in action.packs}
    if set(powers) - set(simulation.packs):
        raise InvalidPreview("planned action contains an unknown pack")
    projected = {pack_id: pack.energy_kwh for pack_id, pack in simulation.packs.items()}
    charges: list[ChargeAllocation] = []
    exports: list[Allocation] = []
    for pack_id, pack in simulation.packs.items():
        power = powers.get(pack_id)
        if power is None:
            if pack.quarantined:
                continue
            raise InvalidPreview(f"planned action is missing pack {pack_id}")
        if power.charge_kw > 1e-12:
            imported = power.charge_kw * simulation.step_hours
            added = imported * pack.eta_charge
            projected[pack_id] += added
            charges.append(ChargeAllocation(
                pack_id, power.charge_kw, imported, added, projected[pack_id]
            ))
        if power.discharge_kw > 1e-12:
            exported = power.discharge_kw * simulation.step_hours
            removed = exported / pack.eta_discharge
            projected[pack_id] -= removed
            exports.append(Allocation(
                pack_id, power.discharge_kw, exported, removed, projected[pack_id]
            ))

    import_kw = sum(item.power_kw for item in charges)
    import_kwh = sum(item.import_kwh for item in charges)
    export_kw = sum(item.power_kw for item in exports)
    export_kwh = sum(item.export_kwh for item in exports)
    service_feasible = all(
        item.pack_id is not None
        and simulation.packs[item.pack_id].available
        and projected[item.pack_id] >= item.min_energy_kwh
        for item in simulation.reservations
    )
    wear = simulation.wear_brl_per_dc_kwh * (
        sum(item.energy_added_kwh for item in charges)
        + sum(item.energy_removed_kwh for item in exports)
    )
    margin = (export_kwh * (simulation.sell_price_brl_per_kwh - simulation.export_fee_brl_per_kwh)
              - import_kwh * simulation.buy_price_brl_per_kwh - wear)
    mode = "charge" if import_kw > 1e-12 else "export" if export_kw > 1e-12 else "hold"
    return Preview(
        simulation.version, mode, False, tuple(exports), tuple(charges),
        import_kw, import_kwh, export_kw, export_kwh, margin, service_feasible,
    )


def _benchmark_action(simulation: Simulation, policy: str,
                      target_stock: dict[str, float],
                      family_floors: dict[str, float]) -> StepAction:
    packs = tuple(sorted(
        (pack for pack in simulation.packs.values() if not pack.quarantined),
        key=lambda pack: pack.id,
    ))
    powers = {pack.id: PackPower(pack.id, 0.0, 0.0) for pack in packs}
    reserved = {item.pack_id for item in simulation.reservations if item.pack_id is not None}
    if policy == "A":
        stock = _stock_by_family(tuple(simulation.packs.values()))
        site_left = simulation.site_import_kw
        order = sorted(packs, key=lambda pack: (
            0 if pack.id in reserved else 1,
            min((item.due_at for item in simulation.reservations if item.pack_id == pack.id),
                default=""),
            pack.family,
            pack.id,
        ))
        for pack in order:
            if (not pack.available or pack.max_energy_kwh is None
                    or pack.max_charge_kw <= 0 or site_left <= 0):
                continue
            family_gap = max(0.0, target_stock.get(pack.family, 0.0)
                             - stock.get(pack.family, 0.0))
            reserve_gap = max((item.min_energy_kwh - pack.energy_kwh
                               for item in simulation.reservations if item.pack_id == pack.id),
                              default=0.0)
            target_dc = min(pack.max_energy_kwh - pack.energy_kwh,
                            max(family_gap, reserve_gap))
            power = min(pack.max_charge_kw, site_left,
                        target_dc / (pack.eta_charge * simulation.step_hours))
            if power > 0:
                powers[pack.id] = PackPower(pack.id, power, 0.0)
                added = power * simulation.step_hours * pack.eta_charge
                stock[pack.family] = stock.get(pack.family, 0.0) + added
                site_left -= power
        charge_kw = sum(item.charge_kw for item in powers.values())
        return StepAction(tuple(powers.values()), charge_kw, 0.0)

    service_ready = all(
        item.pack_id is not None
        and simulation.packs[item.pack_id].available
        and not simulation.packs[item.pack_id].quarantined
        and simulation.packs[item.pack_id].energy_kwh >= item.min_energy_kwh
        for item in simulation.reservations
    )
    if simulation.sell_price_brl_per_kwh >= BENCHMARK_SELL_THRESHOLD:
        if service_ready:
            site_left = simulation.site_export_kw
            anchors = {
                family: next((pack.id for pack in packs
                              if pack.family == family and pack.available
                              and pack.energy_kwh + 1e-9 >= floor), None)
                for family, floor in family_floors.items()
            }
            for pack in packs:
                if (not pack.available or pack.id in reserved or site_left <= 0
                        or anchors.get(pack.family) is None):
                    continue
                residual = max(
                    pack.min_residual_kwh,
                    family_floors.get(pack.family, 0.0)
                    if pack.id == anchors.get(pack.family) else 0.0,
                )
                power = min(
                    pack.max_export_kw,
                    site_left,
                    max(0.0, pack.energy_kwh - residual)
                    * pack.eta_discharge / simulation.step_hours,
                )
                if power > 0:
                    powers[pack.id] = PackPower(pack.id, 0.0, power)
                    site_left -= power
    elif simulation.buy_price_brl_per_kwh <= BENCHMARK_BUY_THRESHOLD:
        site_left = simulation.site_import_kw
        for pack in packs:
            if (not pack.available or pack.max_energy_kwh is None
                    or pack.max_charge_kw <= 0 or site_left <= 0):
                continue
            headroom = pack.max_energy_kwh - pack.energy_kwh
            power = min(
                pack.max_charge_kw,
                site_left,
                headroom / (pack.eta_charge * simulation.step_hours),
            )
            if power > 0:
                powers[pack.id] = PackPower(pack.id, power, 0.0)
                site_left -= power
    charge_kw = sum(item.charge_kw for item in powers.values())
    export_kw = sum(item.discharge_kw for item in powers.values())
    return StepAction(tuple(powers.values()), charge_kw, export_kw)


def _benchmark_safe_preview(simulation: Simulation) -> Preview:
    recovery = simulation.preview()
    if recovery.export_kw == 0:
        return recovery
    return _preview_mpc_action(
        simulation,
        StepAction(tuple(
            PackPower(pack.id, 0.0, 0.0)
            for pack in simulation.packs.values() if not pack.quarantined
        ), 0.0, 0.0),
    )


def _stock_by_family(packs: tuple[Pack, ...], *, dispatchable: bool = False) -> dict[str, float]:
    stock: dict[str, float] = {}
    for pack in packs:
        if dispatchable and (not pack.available or pack.quarantined):
            continue
        stock[pack.family] = stock.get(pack.family, 0.0) + pack.energy_kwh
    return dict(sorted(stock.items()))


def _ready_pack_floor_violations(packs: tuple[Pack, ...],
                                 floors: dict[str, float]) -> int:
    return sum(
        not any(pack.family == family and pack.available and not pack.quarantined
                and pack.energy_kwh + 1e-9 >= floor for pack in packs)
        for family, floor in floors.items()
    )


def _policy_benchmark() -> dict[str, object]:
    descriptions = {
        "A": "Maintain initial family stock targets (X 9.00, Y 3.00 kWh); never export.",
        "B": ("Buy at or below R$0.35/kWh; sell at or above R$0.60/kWh; "
              "keep one ready pack per family at its fixed stock floor (X 4.25, Y 2.50 kWh)."),
        "C": "Current deterministic 32-interval rolling MPC; validate and commit each action.",
    }
    episodes = []
    for episode_id, start, summary in (
        ("S01", 0, "The current buy is R$0.35/kWh; the initial 32-price window later reaches R$1.20/kWh sell."),
        ("S02", 48, "The initial 32-price window buys at R$0.35/kWh and sells at R$0.50/kWh."),
    ):
        initial = appendix_a()
        due_at = _virtual_time(APPENDIX_A_MPC_PROFILE, start + BENCHMARK_SWAP_CURSOR)[11:16]
        reservations = tuple(replace(item, due_at=due_at) for item in initial.reservations)
        event = {
            "cursor": BENCHMARK_SWAP_CURSOR,
            "source_cursor": start + BENCHMARK_SWAP_CURSOR,
            "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, start + BENCHMARK_SWAP_CURSOR),
            "type": "swap.fulfilled",
            "reservation_id": "swap-a",
            "delivered_pack_id": "A",
            "returned_pack_id": "return-swap-a",
            "returned_energy_kwh": 1.0,
        }
        input_data = {
            "episode_id": episode_id,
            "seed": 0,
            "source_cursor": start,
            "scenario_version": SCENARIO_VERSION,
            "profile_version": APPENDIX_A_MPC_PROFILE.version,
            "known_buy_prices_brl_per_kwh": APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh[
                start:start + BENCHMARK_INTERVALS + HORIZON_STEPS - 1
            ],
            "known_sell_prices_brl_per_kwh": APPENDIX_A_MPC_PROFILE.sell_prices_brl_per_kwh[
                start:start + BENCHMARK_INTERVALS + HORIZON_STEPS - 1
            ],
            "packs": [asdict(pack) for pack in initial.packs.values()],
            "reservations": [asdict(item) for item in reservations],
            "events": [event],
            "limits": {
                "site_import_kw": initial.site_import_kw,
                "site_export_kw": initial.site_export_kw,
                "step_hours": initial.step_hours,
            },
        }
        input_hash_value = hashlib.sha256(_json(input_data).encode("utf-8")).hexdigest()
        initial_stock = _stock_by_family(tuple(initial.packs.values()))
        target_stock = dict(initial_stock)
        family_floors = dict(BENCHMARK_FAMILY_STOCK_FLOORS_KWH)
        policies = []

        for policy in ("A", "B", "C"):
            state_packs = tuple(initial.packs.values())
            state_reservations = reservations
            state_swaps: tuple[SwapLedgerEntry, ...] = ()
            state_version = 0
            entries: list[LedgerEntry] = []
            on_time_swaps = 0
            vetoes = planner_failures = fallbacks = floor_violations = 0
            for offset in range(BENCHMARK_INTERVALS):
                cursor = start + offset
                simulation = Simulation(
                    packs=state_packs,
                    reservations=state_reservations,
                    swap_ledger=state_swaps,
                    step_hours=initial.step_hours,
                    site_export_kw=initial.site_export_kw,
                    site_import_kw=initial.site_import_kw,
                    buy_price_brl_per_kwh=APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh[cursor],
                    sell_price_brl_per_kwh=APPENDIX_A_MPC_PROFILE.sell_prices_brl_per_kwh[cursor],
                    export_fee_brl_per_kwh=initial.export_fee_brl_per_kwh,
                    wear_brl_per_dc_kwh=initial.wear_brl_per_dc_kwh,
                )
                simulation.version = state_version
                if offset == BENCHMARK_SWAP_CURSOR:
                    simulation.fulfill_swap(
                        event["reservation_id"], event["delivered_pack_id"],
                        event["returned_pack_id"], event["returned_energy_kwh"],
                    )
                    on_time_swaps += int(cursor <= _deadline_cursor(due_at, APPENDIX_A_MPC_PROFILE))

                fallback = False
                try:
                    if policy == "C":
                        data = _mpc_input(simulation, simulation.version,
                                          APPENDIX_A_MPC_PROFILE, cursor)
                        plan = plan_mpc(data)
                        validate_plan(data, plan)
                        if (not plan.hold_reserves_feasible
                                or any(not item.feasible for item in plan.reservations)):
                            raise InvalidPlan("MPC plan cannot preserve a firm reservation")
                        preview = _preview_mpc_action(simulation, plan.action)
                    else:
                        preview = _preview_mpc_action(
                            simulation, _benchmark_action(
                                simulation, policy, target_stock, family_floors
                            )
                        )
                    entry = simulation.commit(preview, planned=True)
                except PlanningError:
                    planner_failures += 1
                    fallback = True
                except (InvalidPlan, StalePlan, InvalidPreview, ValueError):
                    vetoes += 1
                    fallback = True
                if fallback:
                    fallbacks += 1
                    entry = simulation.commit(_benchmark_safe_preview(simulation), planned=True)

                entries.append(entry)
                if policy == "B":
                    floor_violations += _ready_pack_floor_violations(
                        tuple(simulation.packs.values()), family_floors
                    )
                state_packs = tuple(simulation.packs.values())
                state_reservations = tuple(simulation.reservations)
                state_swaps = tuple(simulation.swap_ledger)
                state_version = simulation.version

            final_packs = tuple(simulation.packs.values())
            terminal = _stock_by_family(final_packs)
            target_shortfall = {
                family: max(0.0, target - terminal.get(family, 0.0))
                for family, target in sorted(target_stock.items())
            }
            dispatch = entries[0]
            margin_components = {
                "sale_revenue_brl": sum(
                    item.export_kwh * APPENDIX_A_MPC_PROFILE.sell_prices_brl_per_kwh[start + index]
                    for index, item in enumerate(entries)
                ),
                "purchase_cost_brl": sum(
                    item.import_kwh * APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh[start + index]
                    for index, item in enumerate(entries)
                ),
                "export_fees_brl": sum(
                    item.export_kwh * initial.export_fee_brl_per_kwh for item in entries
                ),
                "synthetic_wear_brl": sum(
                    initial.wear_brl_per_dc_kwh * (
                        sum(charge.energy_added_kwh for charge in item.charge_allocations)
                        + sum(export.energy_removed_kwh for export in item.allocations)
                    )
                    for item in entries
                ),
            }
            initial_energy_kwh = sum(pack.energy_kwh for pack in initial.packs.values())
            stock_change_from_swaps = sum(
                swap.returned_energy_kwh - swap.delivered_energy_kwh for swap in state_swaps
            )
            throughput_change = sum(
                sum(charge.energy_added_kwh for charge in item.charge_allocations)
                - sum(export.energy_removed_kwh for export in item.allocations)
                for item in entries
            )
            energy_balance_error = (
                sum(pack.energy_kwh for pack in final_packs)
                - initial_energy_kwh - stock_change_from_swaps - throughput_change
            )
            ledger_hash = hashlib.sha256(_json({
                "ledger": [asdict(item) for item in entries],
                "swaps": [asdict(item) for item in state_swaps],
            }).encode("utf-8")).hexdigest()
            policies.append({
                "id": policy,
                "description": descriptions[policy],
                "input_sha256": input_hash_value,
                "ledger_sha256": ledger_hash,
                "initial_stock_kwh_by_family": initial_stock,
                "first_action": {
                    "mode": dispatch.mode,
                    "import_kw": dispatch.import_kw,
                    "import_kwh": dispatch.import_kwh,
                    "export_kw": dispatch.export_kw,
                    "export_kwh": dispatch.export_kwh,
                    "service_feasible": dispatch.service_feasible,
                },
                "metrics": {
                    "imported_kwh": sum(item.import_kwh for item in entries),
                    "exported_kwh": sum(item.export_kwh for item in entries),
                    "net_energy_margin_brl": sum(item.margin_brl for item in entries),
                    "margin_components_brl": margin_components,
                    "energy_balance_error_kwh": energy_balance_error,
                    "swaps_on_time": on_time_swaps,
                    "swaps_total": 1,
                    "terminal_stock_kwh_by_family": terminal,
                    "terminal_dispatchable_kwh_by_family": _stock_by_family(
                        final_packs, dispatchable=True
                    ),
                    "terminal_target_kwh_by_family": target_stock,
                    "fixed_stock_floor_kwh_by_family": family_floors,
                    "terminal_target_shortfall_kwh_by_family": target_shortfall,
                    "stock_floor_violations": floor_violations,
                    "violations": 0,
                    "vetoes": vetoes,
                    "fallback_steps": fallbacks,
                    "planner_failures": planner_failures,
                    "validated_intervals": len(entries),
                },
            })

        episodes.append({
            "episode_id": episode_id,
            "description": summary,
            "seed": 0,
            "source_cursor": start,
            "intervals": BENCHMARK_INTERVALS,
            "interval_minutes": APPENDIX_A_MPC_PROFILE.interval_minutes,
            "forecast_intervals": HORIZON_STEPS,
            "profile_version": APPENDIX_A_MPC_PROFILE.version,
            "input_sha256": input_hash_value,
            "events": [event],
            "policies": policies,
        })

    return {
        "synthetic": True,
        "benchmark_version": "policy-comparison-v1",
        "units": {"energy": "kWh AC", "margin": "BRL", "tariff": "BRL/kWh"},
        "comparison_note": (
            "S01/S02 are 32-interval (8-hour) episodes. Raw energy margins appear with terminal "
            "stock and service; different terminal stocks are not equivalent outcomes. "
            "No policy is declared superior."
        ),
        "tie_break": (
            "A prioritizes reserved packs then due time/family/ID; B uses pack ID and sells before buying "
            "when both thresholds match; MPC uses its deterministic solver and pack-ID order."
        ),
        "policies": [{"id": policy, "description": descriptions[policy]}
                     for policy in ("A", "B", "C")],
        "episodes": episodes,
    }


def _metrics(state: dict[str, object]) -> dict[str, float]:
    ledger = state["ledger"]
    return {
        "import_kwh": sum(item["import_kwh"] for item in ledger),  # type: ignore[union-attr]
        "export_kwh": sum(item["export_kwh"] for item in ledger),  # type: ignore[union-attr]
        "margin_brl": sum(item["margin_brl"] for item in ledger),  # type: ignore[union-attr]
    }


def _run_view(row: sqlite3.Row) -> dict[str, object]:
    state = json.loads(row["state_json"])
    strategy = state.get("execution_strategy", BASELINE_STRATEGY)
    if strategy not in {BASELINE_STRATEGY, MPC_STRATEGY}:
        strategy = BASELINE_STRATEGY
    cursor = state.get("cursor")
    legacy_committed = cursor is None and bool(state["ledger"])
    status = ("committed" if legacy_committed else "open") if cursor is None else (
        "completed" if cursor >= REPLAY_INTERVALS else "running" if cursor else "open"
    )
    return {
        "run_id": row["run_id"],
        "scenario_id": row["scenario_id"],
        "scenario_version": row["scenario_version"],
        "created_at": row["created_at"],
        "mode": "baseline",
        "strategy": strategy,
        "status": status,
        "snapshot_version": row["snapshot_version"],
        "cursor": cursor,
        "replay_intervals": REPLAY_INTERVALS,
        "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor) if cursor is not None else None,
        "tariff_profile_version": state.get("tariff_profile_version"),
        "tariff_overrides": state.get("tariff_overrides", {}),
        "step_hours": state["settings"]["step_hours"],
        "site_export_kw": state["settings"]["site_export_kw"],
        "effective_site_export_kw": (
            0.0 if state.get("telemetry_expired", False)
            else state["settings"]["site_export_kw"]
        ),
        "telemetry_expired": state.get("telemetry_expired", False),
        "fallback_reason": (
            "telemetry_expired" if state.get("telemetry_expired", False) else None
        ),
        "packs": [
            {**pack, "quarantined": pack.get("quarantined", False)}
            for pack in state["packs"]
        ],
        "reservations": state["reservations"],
        "ledger": state["ledger"],
        "swap_ledger": state.get("swap_ledger", []),
        "metrics": _metrics(state),
    }


def _report_csv(report: dict[str, object]) -> str:
    fields = (
        "record_type", "schema_version", "run_id", "scenario_id", "scenario_version",
        "snapshot_version", "status", "strategy", "trace_id", "record_seq", "cursor",
        "virtual_time", "metric", "value", "unit", "import_kw", "export_kw",
        "import_kwh", "export_kwh", "margin_brl", "details_json",
    )
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\r\n")
    writer.writeheader()

    common = {
        "schema_version": REPORT_CSV_VERSION,
        "run_id": report["run_id"],
        "scenario_id": report["scenario_id"],
        "scenario_version": report["scenario_version"],
        "snapshot_version": report["snapshot_version"],
        "status": report["status"],
        "strategy": report["strategy"],
        "trace_id": report["trace_id"],
    }
    units = report["units"]
    metrics = report["metrics"]
    writer.writerow({
        **common,
        "record_type": "run",
        "cursor": report["cursor"],
        "virtual_time": report["virtual_time"],
        "details_json": json.dumps({
            "created_at": report["created_at"],
            "replay_intervals": report["replay_intervals"],
            "tariff_profile_version": report["tariff_profile_version"],
            "step_hours": report["step_hours"],
            "units": units,
        }, sort_keys=True, separators=(",", ":")),
    })

    metric_units = {
        "import_kwh": units["energy"],
        "export_kwh": units["energy"],
        "margin_brl": units["margin"],
    }
    for metric, unit in metric_units.items():
        writer.writerow({**common, "record_type": "metric", "metric": metric,
                         "value": metrics[metric], "unit": unit})

    for sequence, entry in enumerate(report["ledger"], start=1):
        writer.writerow({
            **common,
            "record_type": "step",
            "record_seq": sequence,
            "cursor": entry.get("cursor"),
            "virtual_time": entry.get("virtual_time"),
            "import_kw": entry.get("import_kw"),
            "export_kw": entry.get("export_kw"),
            "import_kwh": entry.get("import_kwh"),
            "export_kwh": entry.get("export_kwh"),
            "margin_brl": entry.get("margin_brl"),
            "details_json": json.dumps(entry, sort_keys=True, separators=(",", ":")),
        })

    for event in report["trace"]:
        writer.writerow({
            **common,
            "record_type": "event",
            "record_seq": event.get("seq"),
            "virtual_time": event.get("at"),
            "details_json": json.dumps(event, sort_keys=True, separators=(",", ":")),
        })
    return output.getvalue()


class Store:
    def __init__(self, path: Path | None = None, *, profile: str = "sqlite",
                 database_url: str | None = None) -> None:
        normalized = profile.strip().lower()
        if normalized == "postgresql":
            normalized = "postgres"
        if normalized not in {"sqlite", "postgres"}:
            raise ValueError("APP_PROFILE must be 'sqlite' or 'postgres'.")
        if normalized == "postgres" and not database_url:
            raise ValueError("DATABASE_URL is required for APP_PROFILE=postgres.")
        if normalized == "postgres" and urlsplit(database_url).scheme.lower() not in {"postgres", "postgresql"}:
            raise ValueError("DATABASE_URL must use the postgres or postgresql scheme.")
        if normalized == "sqlite" and database_url:
            raise ValueError("DATABASE_URL requires APP_PROFILE=postgres; storage profiles cannot be mixed.")
        self.profile = normalized
        self.database_url = database_url
        self.path = (path or (Path.home() / ".swapgrid-desk" / "runs.sqlite3")) if normalized == "sqlite" else None
        self.initialization_error: Exception | None = None
        self._lock = threading.RLock()
        self.instance_id = str(uuid.uuid4())

    @contextmanager
    def connection(self):
        if self.profile == "sqlite":
            assert self.path is not None
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            try:
                yield connection
            finally:
                connection.close()
            return

        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(
            self.database_url,
            connect_timeout=3,
            autocommit=True,
            row_factory=dict_row,
        )
        connection = _PostgresConnection(raw)
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        lock = self._lock if self.profile == "sqlite" else nullcontext()
        with lock, self.connection() as connection:
            if self.profile == "sqlite":
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    yield connection
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            else:
                with connection.raw.transaction():
                    yield connection

    def session_for_token(self, token: str | None, now: str) -> tuple[str, str] | None:
        if not token or len(token) > 128:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self.connection() as connection:
            row = connection.execute(
                "SELECT session_id, expires_at FROM session_credentials "
                "WHERE credential_hash = ? AND expires_at > ?",
                (token_hash, now),
            ).fetchone()
        if row is None:
            return None
        return str(row["session_id"]), str(row["expires_at"])

    def create_session(self, session_id: str, token: str, created_at: str, expires_at: str) -> None:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM session_credentials WHERE expires_at <= ?", (created_at,)
            )
            connection.execute(
                "INSERT INTO session_credentials(session_id, credential_hash, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id, token_hash, created_at, expires_at),
            )

    def ensure_model_routing_budget(
        self,
        budget_id: str,
        session_id: str,
        input_version: int,
        input_hash: str,
        created_at: str,
        deadline_at: str,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO model_routing_budgets "
                "(budget_id, session_id, input_version, input_hash, created_at, deadline_at, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, 0) ON CONFLICT(budget_id) DO NOTHING",
                (budget_id, session_id, input_version, input_hash, created_at, deadline_at),
            )
            row = connection.execute(
                "SELECT session_id, input_version, input_hash FROM model_routing_budgets WHERE budget_id = ?",
                (budget_id,),
            ).fetchone()
            if row is None or (
                str(row["session_id"]) != session_id
                or int(row["input_version"]) != input_version
                or str(row["input_hash"]) != input_hash
            ):
                raise ValueError("routing budget identity does not match the persisted task")

    def reserve_model_provider_attempt(
        self,
        *,
        budget_id: str,
        session_id: str,
        role: str,
        task_id: str,
        provider: str,
        model: str,
        limits: dict[str, int | float],
        now: datetime | None = None,
    ) -> AttemptReservation:
        now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_text = now_dt.isoformat()
        quota_day = now_dt.date().isoformat()
        is_postgres = self.profile == "postgres"
        lock = " FOR UPDATE" if is_postgres else ""
        with self.transaction() as connection:
            budget = connection.execute(
                "SELECT * FROM model_routing_budgets WHERE budget_id = ?" + lock,
                (budget_id,),
            ).fetchone()
            if budget is None or str(budget["session_id"]) != session_id:
                raise ProviderRoutingError("provider_disabled")
            if datetime.fromisoformat(str(budget["deadline_at"]).replace("Z", "+00:00")) <= now_dt:
                raise ProviderRoutingError("deadline_exceeded")
            max_attempts = int(limits["attempts_per_round"])
            if int(budget["attempts"]) >= max_attempts:
                raise ProviderRoutingError("budget_exhausted")

            connection.execute(
                "INSERT INTO model_daily_quotas(quota_day, attempts) VALUES (?, 0) "
                "ON CONFLICT(quota_day) DO NOTHING",
                (quota_day,),
            )
            daily = connection.execute(
                "SELECT attempts FROM model_daily_quotas WHERE quota_day = ?" + lock,
                (quota_day,),
            ).fetchone()
            global_limit = int(limits["attempts_per_day"])
            if daily is None or int(daily["attempts"]) >= global_limit:
                raise ProviderRoutingError("daily_quota_exhausted")

            connection.execute(
                "INSERT INTO model_provider_daily_quotas(quota_day, provider, attempts) "
                "VALUES (?, ?, 0) ON CONFLICT(quota_day, provider) DO NOTHING",
                (quota_day, provider),
            )
            provider_daily = connection.execute(
                "SELECT attempts FROM model_provider_daily_quotas "
                "WHERE quota_day = ? AND provider = ?" + lock,
                (quota_day, provider),
            ).fetchone()
            provider_limit = int(limits.get(f"{provider}_attempts_per_day", global_limit))
            if provider_daily is None or int(provider_daily["attempts"]) >= provider_limit:
                raise ProviderRoutingError("provider_daily_quota_exhausted")

            connection.execute(
                "INSERT INTO model_provider_state(provider, updated_at) VALUES (?, ?) "
                "ON CONFLICT(provider) DO NOTHING",
                (provider, now_text),
            )
            provider_state = connection.execute(
                "SELECT disabled, cooldown_until, probe_lease_until FROM model_provider_state "
                "WHERE provider = ?" + lock,
                (provider,),
            ).fetchone()
            if provider_state is None or bool(provider_state["disabled"]):
                raise ProviderRoutingError("provider_disabled")
            cooldown_value = provider_state["cooldown_until"]
            cooldown_until = (
                datetime.fromisoformat(str(cooldown_value).replace("Z", "+00:00"))
                if cooldown_value is not None else None
            )
            probe_value = provider_state["probe_lease_until"]
            probe_until = (
                datetime.fromisoformat(str(probe_value).replace("Z", "+00:00"))
                if probe_value is not None else None
            )
            if cooldown_until is not None and cooldown_until > now_dt:
                raise ProviderRoutingError("provider_unavailable")
            is_probe = cooldown_until is not None
            if is_probe and probe_until is not None and probe_until > now_dt:
                raise ProviderRoutingError("provider_unavailable")

            reservation = connection.execute(
                "SELECT 1 FROM live_round_reservations WHERE budget_id = ?",
                (budget_id,),
            ).fetchone()
            slot = connection.execute(
                "SELECT slot FROM live_round_slots WHERE budget_id = ?",
                (budget_id,),
            ).fetchone()
            if slot is None:
                if reservation is None:
                    cutoff = (now_dt - timedelta(seconds=int(limits["session_window_seconds"]))).isoformat()
                    connection.execute(
                        "INSERT INTO model_session_quota_locks(session_id, updated_at) VALUES (?, ?) "
                        "ON CONFLICT(session_id) DO NOTHING",
                        (session_id, now_text),
                    )
                    connection.execute(
                        "SELECT session_id FROM model_session_quota_locks WHERE session_id = ?" + lock,
                        (session_id,),
                    ).fetchone()
                    session_rounds = connection.execute(
                        "SELECT COUNT(*) FROM live_round_reservations "
                        "WHERE session_id = ? AND created_at > ?",
                        (session_id, cutoff),
                    ).fetchone()[0]
                    if int(session_rounds) >= int(limits["rounds_per_session"]):
                        raise ProviderRoutingError("live_quota_exhausted")
                concurrency_limit = int(limits["max_concurrent_rounds"])
                slot_sql = (
                    "SELECT slot FROM live_round_slots WHERE slot < ? "
                    "AND (expires_at IS NULL OR expires_at <= ?) ORDER BY slot LIMIT 1"
                )
                if is_postgres:
                    slot_sql += " FOR UPDATE SKIP LOCKED"
                slot = connection.execute(slot_sql, (concurrency_limit, now_text)).fetchone()
                if slot is None:
                    raise ProviderRoutingError("live_concurrency_limited")
                deadline_dt = datetime.fromisoformat(str(budget["deadline_at"]).replace("Z", "+00:00"))
                lease_until = (deadline_dt + timedelta(seconds=5)).isoformat()
                connection.execute(
                    "UPDATE live_round_slots SET budget_id = ?, expires_at = ? WHERE slot = ?",
                    (budget_id, lease_until, int(slot["slot"])),
                )
                if reservation is None:
                    connection.execute(
                        "INSERT INTO live_round_reservations(budget_id, session_id, created_at) "
                        "VALUES (?, ?, ?)",
                        (budget_id, session_id, now_text),
                    )
            elif reservation is None:
                connection.execute(
                    "INSERT INTO live_round_reservations(budget_id, session_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (budget_id, session_id, now_text),
                )

            prior_initial = connection.execute(
                "SELECT 1 FROM model_provider_attempts WHERE budget_id = ? AND role = ? LIMIT 1",
                (budget_id, role),
            ).fetchone()
            if prior_initial is None:
                initial_count = connection.execute(
                    "SELECT COUNT(DISTINCT role) FROM model_provider_attempts WHERE budget_id = ? "
                    "AND attempt_kind IN ('initial', 'probe')",
                    (budget_id,),
                ).fetchone()[0]
                if int(initial_count) >= int(limits["initial_calls_per_round"]):
                    raise ProviderRoutingError("budget_exhausted")
                attempt_kind = "probe" if is_probe else "initial"
            else:
                attempt_kind = "probe" if is_probe else "fallback"

            attempt_index = int(budget["attempts"]) + 1
            attempt_id = f"{budget_id}:{attempt_index}"
            connection.execute(
                "UPDATE model_daily_quotas SET attempts = attempts + 1 WHERE quota_day = ?",
                (quota_day,),
            )
            connection.execute(
                "UPDATE model_provider_daily_quotas SET attempts = attempts + 1 "
                "WHERE quota_day = ? AND provider = ?",
                (quota_day, provider),
            )
            connection.execute(
                "UPDATE model_routing_budgets SET attempts = attempts + 1 WHERE budget_id = ?",
                (budget_id,),
            )
            connection.execute(
                "INSERT INTO model_provider_attempts "
                "(budget_id, attempt_index, attempt_id, role, task_id, provider, model, attempt_kind, status, reserved_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started', ?)",
                (budget_id, attempt_index, attempt_id, role, task_id, provider, model, attempt_kind, now_text),
            )
            if is_probe:
                probe_lease = (now_dt + timedelta(seconds=DEFAULT_LIVE_ROUND_DEADLINE_SECONDS + 2)).isoformat()
                connection.execute(
                    "UPDATE model_provider_state SET probe_lease_until = ?, updated_at = ? WHERE provider = ?",
                    (probe_lease, now_text, provider),
                )
            return AttemptReservation(attempt_index, attempt_kind, attempt_id)

    def finish_model_provider_attempt(
        self,
        reservation: AttemptReservation,
        provider: str,
        status: str,
        usage: dict[str, object],
        latency_ms: int,
        retry_after_seconds: float | None,
    ) -> None:
        now_dt = datetime.now(timezone.utc)
        now_text = now_dt.isoformat()
        with self.transaction() as connection:
            connection.execute(
                "UPDATE model_provider_attempts SET status = ?, finished_at = ?, latency_ms = ?, usage_json = ? "
                "WHERE attempt_id = ?",
                (status, now_text, max(0, int(latency_ms)), _json(usage), reservation.attempt_id),
            )
            connection.execute(
                "INSERT INTO model_provider_state(provider, updated_at) VALUES (?, ?) "
                "ON CONFLICT(provider) DO NOTHING",
                (provider, now_text),
            )
            state = connection.execute(
                "SELECT probe_lease_until FROM model_provider_state WHERE provider = ?",
                (provider,),
            ).fetchone()
            if status == "rate_limited":
                cooldown = max(0.0, 60.0 if retry_after_seconds is None else retry_after_seconds)
                try:
                    cooldown_until = (now_dt + timedelta(seconds=cooldown)).isoformat()
                except OverflowError:
                    cooldown_until = datetime.max.replace(tzinfo=timezone.utc).isoformat()
                connection.execute(
                    "UPDATE model_provider_state SET cooldown_until = ?, probe_lease_until = NULL, updated_at = ? "
                    "WHERE provider = ?",
                    (cooldown_until, now_text, provider),
                )
            elif status == "auth_error":
                connection.execute(
                    "UPDATE model_provider_state SET disabled = 1, probe_lease_until = NULL, "
                    "alert_code = 'provider_auth_rejected', alert_at = ?, updated_at = ? WHERE provider = ?",
                    (now_text, now_text, provider),
                )
                connection.execute(
                    "INSERT INTO model_route_alerts(provider, code, created_at) "
                    "VALUES (?, 'provider_auth_rejected', ?)",
                    (provider, now_text),
                )
            elif status == "model_unavailable":
                connection.execute(
                    "UPDATE model_provider_state SET disabled = 1, probe_lease_until = NULL, "
                    "alert_code = 'provider_model_unavailable', alert_at = ?, updated_at = ? WHERE provider = ?",
                    (now_text, now_text, provider),
                )
                connection.execute(
                    "INSERT INTO model_route_alerts(provider, code, created_at) "
                    "VALUES (?, 'provider_model_unavailable', ?)",
                    (provider, now_text),
                )
            elif status == "validated":
                connection.execute(
                    "UPDATE model_provider_state SET cooldown_until = NULL, probe_lease_until = NULL, "
                    "updated_at = ? WHERE provider = ? AND disabled = 0",
                    (now_text, provider),
                )
            elif state is not None and state["probe_lease_until"] is not None:
                cooldown_until = (now_dt + timedelta(seconds=60)).isoformat()
                connection.execute(
                    "UPDATE model_provider_state SET cooldown_until = ?, probe_lease_until = NULL, "
                    "updated_at = ? WHERE provider = ?",
                    (cooldown_until, now_text, provider),
                )

    def reserve_model_continuation(self, budget_id: str, role: str) -> bool:
        now_text = datetime.now(timezone.utc).isoformat()
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT deadline_at FROM model_routing_budgets WHERE budget_id = ?",
                (budget_id,),
            ).fetchone()
            if row is None or datetime.fromisoformat(str(row["deadline_at"]).replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                return False
            cursor = connection.execute(
                "INSERT INTO model_role_continuations(budget_id, role, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(budget_id, role) DO NOTHING",
                (budget_id, role, now_text),
            )
            return cursor.rowcount == 1

    def release_live_round(self, budget_id: str, *, evaluation_round: bool = True) -> None:
        with self.transaction() as connection:
            if evaluation_round:
                running = connection.execute(
                    "SELECT 1 FROM evaluation_briefs WHERE round_id = ? AND status = 'running' "
                    "AND lease_until > ? LIMIT 1",
                    (budget_id, datetime.now(timezone.utc).isoformat()),
                ).fetchone()
                if running is not None:
                    return
            connection.execute(
                "UPDATE live_round_slots SET budget_id = NULL, expires_at = NULL WHERE budget_id = ?",
                (budget_id,),
            )

    def initialize(self) -> None:
        self.initialization_error = None
        try:
            if self.profile == "postgres":
                self._initialize_postgres()
            else:
                self._initialize_sqlite()
        except Exception as error:
            self.initialization_error = error
            raise

    def _initialize_sqlite(self) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.connection() as connection:
            has_migrations = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
            if has_migrations:
                latest = connection.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                ).fetchone()[0]
                if latest > SCHEMA_VERSION:
                    raise SchemaVersionError("SQLite schema is newer than this application.")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    scenario_id TEXT NOT NULL,
                    scenario_version TEXT NOT NULL,
                    snapshot_version INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    session_id TEXT
                );
                CREATE TABLE IF NOT EXISTS session_credentials (
                    session_id TEXT PRIMARY KEY,
                    credential_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_credentials_expiration
                    ON session_credentials(expires_at);
                CREATE TABLE IF NOT EXISTS commands (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    idempotency_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    command_id TEXT,
                    expected_version INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'applied',
                    attempt INTEGER NOT NULL DEFAULT 0,
                    lease_until TEXT,
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT,
                    request_json TEXT NOT NULL DEFAULT '{}',
                    receipt_json TEXT,
                    last_error_json TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (run_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS trace (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    seq INTEGER NOT NULL,
                    event_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS candidate_sets (
                    candidate_set_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    snapshot_version INTEGER NOT NULL,
                    input_hash TEXT NOT NULL,
                    profile_version TEXT NOT NULL,
                    candidate_ids_json TEXT NOT NULL,
                    candidate_set_hash TEXT NOT NULL,
                    omissions_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('valid', 'invalidated', 'consumed')),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidate_sets_for_run
                    ON candidate_sets(run_id, snapshot_version);
                CREATE TABLE IF NOT EXISTS candidates (
                    candidate_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    candidate_set_id TEXT REFERENCES candidate_sets(candidate_set_id),
                    snapshot_version INTEGER NOT NULL,
                    input_hash TEXT NOT NULL,
                    profile_version TEXT NOT NULL,
                    candidate_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('valid', 'invalidated', 'consumed')),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidates_for_run
                    ON candidates(run_id, snapshot_version);
                CREATE TABLE IF NOT EXISTS decision_quotes (
                    decision_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    snapshot_version INTEGER NOT NULL,
                    cursor INTEGER NOT NULL,
                    input_hash TEXT NOT NULL,
                    candidate_set_id TEXT REFERENCES candidate_sets(candidate_set_id),
                    candidate_set_hash TEXT NOT NULL,
                    candidate_hash TEXT NOT NULL,
                    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
                    status TEXT NOT NULL CHECK (status IN ('issued', 'committed', 'invalidated')),
                    step_idempotency_key TEXT,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(run_id, snapshot_version, cursor, candidate_set_hash)
                );
                CREATE INDEX IF NOT EXISTS decision_quotes_for_run
                    ON decision_quotes(run_id, snapshot_version, cursor, status);
                CREATE TABLE IF NOT EXISTS evaluation_rounds (
                    round_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    snapshot_version INTEGER NOT NULL,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('running', 'retry', 'complete', 'stale')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (run_id, snapshot_version, input_hash)
                );
                CREATE INDEX IF NOT EXISTS evaluation_rounds_for_run
                    ON evaluation_rounds(run_id, snapshot_version, created_at DESC);
                CREATE TABLE IF NOT EXISTS evaluation_briefs (
                    round_id TEXT NOT NULL REFERENCES evaluation_rounds(round_id),
                    role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry', 'completed', 'stale')),
                    role_input_hash TEXT,
                    brief_json TEXT,
                    failure_code TEXT CHECK (failure_code IS NULL OR failure_code IN (
                        'provider_disabled', 'secret_missing', 'eligibility_unconfirmed',
                        'provider_unavailable', 'invalid_response', 'invalid_snapshot', 'snapshot_changed'
                    )),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    lease_until TEXT,
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (round_id, role),
                    CHECK ((status = 'completed' AND brief_json IS NOT NULL) OR
                           (status <> 'completed' AND brief_json IS NULL))
                );
                CREATE INDEX IF NOT EXISTS evaluation_briefs_for_status
                    ON evaluation_briefs(round_id, status, role);
                """
            )
            command_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(commands)")
            }
            command_additions = {
                "command_id": "TEXT",
                "expected_version": "INTEGER NOT NULL DEFAULT 0",
                "status": "TEXT NOT NULL DEFAULT 'applied'",
                "attempt": "INTEGER NOT NULL DEFAULT 0",
                "lease_until": "TEXT",
                "fencing_token": "INTEGER NOT NULL DEFAULT 0",
                "worker_id": "TEXT",
                "request_json": "TEXT NOT NULL DEFAULT '{}'",
                "receipt_json": "TEXT",
                "last_error_json": "TEXT",
                "created_at": "TEXT",
                "updated_at": "TEXT",
            }
            for name, definition in command_additions.items():
                if name not in command_columns:
                    connection.execute(f"ALTER TABLE commands ADD COLUMN {name} {definition}")
            brief_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(evaluation_briefs)")
            }
            brief_additions = {
                "attempt": "INTEGER NOT NULL DEFAULT 0",
                "lease_until": "TEXT",
                "fencing_token": "INTEGER NOT NULL DEFAULT 0",
                "worker_id": "TEXT",
            }
            for name, definition in brief_additions.items():
                if name not in brief_columns:
                    connection.execute(f"ALTER TABLE evaluation_briefs ADD COLUMN {name} {definition}")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS evaluation_briefs_for_lease "
                "ON evaluation_briefs(round_id, status, lease_until)"
            )
            command_rows = connection.execute(
                "SELECT * FROM commands WHERE command_id IS NULL OR created_at IS NULL "
                "OR updated_at IS NULL OR (status = 'applied' AND receipt_json IS NULL)"
            ).fetchall()
            migration_time = datetime.now(timezone.utc).isoformat()
            for command in command_rows:
                command_id = command["command_id"] or str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"swapgrid-command:{command['run_id']}:{command['operation']}:{command['idempotency_key']}",
                ))
                response = json.loads(command["response_json"])
                response_version = response.get("snapshot_version") if isinstance(response, dict) else None
                expected_version = command["expected_version"]
                if expected_version == 0 and isinstance(response_version, int) and response_version > 0:
                    expected_version = response_version - 1
                receipt_json = command["receipt_json"]
                if receipt_json is None and command["status"] == "applied":
                    receipt_json = command["response_json"]
                created_at = command["created_at"] or migration_time
                updated_at = command["updated_at"] or created_at
                connection.execute(
                    "UPDATE commands SET command_id = ?, expected_version = ?, request_json = ?, "
                    "receipt_json = ?, created_at = ?, updated_at = ?, attempt = CASE WHEN attempt = 0 "
                    "AND status = 'applied' THEN 1 ELSE attempt END WHERE run_id = ? AND idempotency_key = ?",
                    (command_id, expected_version, command["request_json"] or "{}", receipt_json,
                     created_at, updated_at, command["run_id"], command["idempotency_key"]),
                )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS commands_by_id ON commands(command_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS commands_for_run_status ON commands(run_id, status, updated_at)"
            )
            # Local SQLite runs have one API worker. A new process owns recovery of its prior leases.
            connection.execute(
                "UPDATE commands SET status = 'retry', lease_until = NULL, worker_id = NULL, updated_at = ? "
                "WHERE status = 'running' AND (worker_id IS NULL OR worker_id != ?)",
                (migration_time, self.instance_id),
            )
            run_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(runs)")
            }
            if "session_id" not in run_columns:
                connection.execute("ALTER TABLE runs ADD COLUMN session_id TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS runs_for_session_created "
                "ON runs(session_id, created_at DESC)"
            )
            candidate_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(candidates)")
            }
            if "candidate_set_id" not in candidate_columns:
                connection.execute("ALTER TABLE candidates ADD COLUMN candidate_set_id TEXT")
            quote_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(decision_quotes)")
            }
            if "candidate_set_id" not in quote_columns:
                connection.execute("ALTER TABLE decision_quotes ADD COLUMN candidate_set_id TEXT")

            legacy_candidates = connection.execute(
                "SELECT candidate_id, run_id, snapshot_version, input_hash, profile_version, "
                "candidate_json, status, created_at FROM candidates "
                "WHERE candidate_set_id IS NULL"
            ).fetchall()
            for candidate in legacy_candidates:
                set_id = str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"swapgrid-candidate-set:{candidate['run_id']}:{candidate['candidate_id']}",
                ))
                candidate_ids = [candidate["candidate_id"]]
                candidate_hashes = {
                    candidate["candidate_id"]: _candidate_digest(candidate["candidate_json"]),
                }
                set_hash = _decision_candidate_set_hash(
                    set_id, int(candidate["snapshot_version"]),
                    candidate["input_hash"], candidate_ids, candidate_hashes,
                )
                connection.execute(
                    "INSERT INTO candidate_sets "
                    "(candidate_set_id, run_id, snapshot_version, input_hash, profile_version, "
                    "candidate_ids_json, candidate_set_hash, omissions_json, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?) ON CONFLICT DO NOTHING",
                    (set_id, candidate["run_id"], candidate["snapshot_version"],
                     candidate["input_hash"], candidate["profile_version"],
                     _json(candidate_ids), set_hash, candidate["status"], candidate["created_at"]),
                )
                connection.execute(
                    "UPDATE candidates SET candidate_set_id = ? WHERE candidate_id = ?",
                    (set_id, candidate["candidate_id"]),
                )
            connection.execute(
                "UPDATE decision_quotes SET candidate_set_id = "
                "(SELECT candidate_set_id FROM candidates "
                " WHERE candidates.candidate_id = decision_quotes.candidate_id) "
                "WHERE candidate_set_id IS NULL"
            )
            # Quotes persisted with the v1 candidate-set contract cannot authorize v2 commits.
            connection.execute(
                "UPDATE decision_quotes SET status = 'invalidated' WHERE status = 'issued'"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            migration_time = datetime.now(timezone.utc).isoformat()
            self._sqlite_migration_6(connection, migration_time)
            self._sqlite_migration_7(connection, migration_time)
            for version, name in POSTGRES_MIGRATIONS:
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, migration_time),
                )
            connection.commit()

    @staticmethod
    def _sqlite_migration_6(connection, migration_time: str) -> None:
        schema_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'evaluation_briefs'"
        ).fetchone()
        schema_sql = str(schema_row["sql"] if schema_row else "").lower()
        if "'decision'" not in schema_sql:
            connection.execute("DROP INDEX IF EXISTS evaluation_briefs_for_status")
            connection.execute("DROP INDEX IF EXISTS evaluation_briefs_for_lease")
            connection.execute("ALTER TABLE evaluation_briefs RENAME TO evaluation_briefs_v5")
            connection.execute(
                """
                CREATE TABLE evaluation_briefs (
                    round_id TEXT NOT NULL REFERENCES evaluation_rounds(round_id),
                    role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry', 'completed', 'stale')),
                    role_input_hash TEXT,
                    brief_json TEXT,
                    failure_code TEXT CHECK (failure_code IS NULL OR failure_code IN (
                        'provider_disabled', 'secret_missing', 'eligibility_unconfirmed',
                        'provider_unavailable', 'invalid_response', 'invalid_snapshot', 'snapshot_changed'
                    )),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    lease_until TEXT,
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (round_id, role),
                    CHECK ((status = 'completed' AND brief_json IS NOT NULL) OR
                           (status <> 'completed' AND brief_json IS NULL))
                )
                """
            )
            connection.execute(
                "INSERT INTO evaluation_briefs "
                "(round_id, role, status, role_input_hash, brief_json, failure_code, attempt, "
                "lease_until, fencing_token, worker_id, updated_at) "
                "SELECT round_id, role, status, role_input_hash, brief_json, failure_code, attempt, "
                "lease_until, fencing_token, worker_id, updated_at FROM evaluation_briefs_v5"
            )
            connection.execute("DROP TABLE evaluation_briefs_v5")
            connection.execute(
                "CREATE INDEX evaluation_briefs_for_status ON evaluation_briefs(round_id, status, role)"
            )
            connection.execute(
                "CREATE INDEX evaluation_briefs_for_lease "
                "ON evaluation_briefs(round_id, status, lease_until)"
            )
        connection.execute(
            "INSERT OR IGNORE INTO evaluation_briefs "
            "(round_id, role, status, role_input_hash, brief_json, failure_code, updated_at) "
            "SELECT round_id, 'decision', "
            "CASE WHEN status = 'stale' THEN 'stale' ELSE 'pending' END, "
            "NULL, NULL, CASE WHEN status = 'stale' THEN 'snapshot_changed' ELSE NULL END, ? "
            "FROM evaluation_rounds",
            (migration_time,),
        )
        connection.execute(
            "UPDATE evaluation_rounds SET status = 'retry', updated_at = ? "
            "WHERE status = 'complete' AND EXISTS ("
            "SELECT 1 FROM evaluation_briefs WHERE evaluation_briefs.round_id = evaluation_rounds.round_id "
            "AND role = 'decision' AND status != 'completed')",
            (migration_time,),
        )

    @staticmethod
    def _sqlite_migration_7(connection, migration_time: str) -> None:
        round_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(evaluation_rounds)")
        }
        if "routing_deadline_at" not in round_columns:
            connection.execute("ALTER TABLE evaluation_rounds ADD COLUMN routing_deadline_at TEXT")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS model_routing_budgets (
                budget_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                input_version INTEGER NOT NULL,
                input_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                deadline_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS live_round_reservations (
                budget_id TEXT PRIMARY KEY REFERENCES model_routing_budgets(budget_id),
                session_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_round_reservations_for_session
                ON live_round_reservations(session_id, created_at);
            CREATE TABLE IF NOT EXISTS model_session_quota_locks (
                session_id TEXT PRIMARY KEY,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS live_round_slots (
                slot INTEGER PRIMARY KEY CHECK (slot IN (0, 1)),
                budget_id TEXT,
                expires_at TEXT
            );
            INSERT OR IGNORE INTO live_round_slots(slot) VALUES (0);
            INSERT OR IGNORE INTO live_round_slots(slot) VALUES (1);
            CREATE TABLE IF NOT EXISTS model_daily_quotas (
                quota_day TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS model_provider_daily_quotas (
                quota_day TEXT NOT NULL,
                provider TEXT NOT NULL CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (quota_day, provider)
            );
            CREATE TABLE IF NOT EXISTS model_provider_attempts (
                budget_id TEXT NOT NULL REFERENCES model_routing_budgets(budget_id),
                attempt_index INTEGER NOT NULL,
                attempt_id TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
                task_id TEXT NOT NULL,
                provider TEXT NOT NULL CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
                model TEXT NOT NULL,
                attempt_kind TEXT NOT NULL CHECK (attempt_kind IN ('initial', 'fallback', 'continuation', 'probe')),
                status TEXT NOT NULL CHECK (status IN (
                    'started', 'validated', 'rate_limited', 'auth_error', 'timeout',
                    'transport_error', 'server_error', 'invalid_response', 'deadline_exceeded',
                    'model_unavailable'
                )),
                reserved_at TEXT NOT NULL,
                finished_at TEXT,
                latency_ms INTEGER,
                usage_json TEXT,
                PRIMARY KEY (budget_id, attempt_index)
            );
            CREATE INDEX IF NOT EXISTS model_provider_attempts_for_day
                ON model_provider_attempts(reserved_at, provider);
            CREATE TABLE IF NOT EXISTS model_role_continuations (
                budget_id TEXT NOT NULL REFERENCES model_routing_budgets(budget_id),
                role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
                created_at TEXT NOT NULL,
                PRIMARY KEY (budget_id, role)
            );
            CREATE TABLE IF NOT EXISTS model_provider_state (
                provider TEXT PRIMARY KEY CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
                disabled INTEGER NOT NULL DEFAULT 0,
                cooldown_until TEXT,
                probe_lease_until TEXT,
                updated_at TEXT NOT NULL,
                alert_code TEXT,
                alert_at TEXT
            );
            CREATE TABLE IF NOT EXISTS model_route_alerts (
                alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                code TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        connection.execute(
            "UPDATE evaluation_rounds SET routing_deadline_at = "
            "strftime('%Y-%m-%dT%H:%M:%f+00:00', created_at, '+12 seconds') "
            "WHERE routing_deadline_at IS NULL"
        )
        connection.execute(
            "INSERT OR IGNORE INTO model_provider_state(provider, updated_at) VALUES "
            "('groq', ?), ('cloudflare', ?), ('gemini', ?)",
            (migration_time, migration_time, migration_time),
        )

    def _initialize_postgres(self) -> None:
        with self.connection() as connection:
            # The advisory lock serializes migrations across concurrently starting API processes.
            with connection.raw.transaction():
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations ("
                    "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                connection.execute("SELECT pg_advisory_xact_lock(?)", (814038821,))
                existing = connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
                applied = {int(row["version"]) for row in existing}
                if applied and max(applied) > SCHEMA_VERSION:
                    raise SchemaVersionError("PostgreSQL schema is newer than this application.")

                for version, name in POSTGRES_MIGRATIONS:
                    if version in applied:
                        continue
                    if version == 1:
                        self._postgres_migration_1(connection)
                    elif version == 2:
                        self._postgres_migration_2(connection)
                    elif version == 3:
                        self._postgres_migration_3(connection)
                    elif version == 4:
                        self._postgres_migration_4(connection)
                    elif version == 5:
                        self._postgres_migration_5(connection)
                    elif version == 6:
                        self._postgres_migration_6(connection)
                    elif version == 7:
                        self._postgres_migration_7(connection)
                    connection.execute(
                        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                        (version, name, datetime.now(timezone.utc).isoformat()),
                    )

    @staticmethod
    def _postgres_migration_1(connection) -> None:
        statements = """
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            scenario_id TEXT NOT NULL,
            scenario_version TEXT NOT NULL,
            snapshot_version INTEGER NOT NULL,
            state_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            session_id TEXT
        );
        CREATE TABLE IF NOT EXISTS session_credentials (
            session_id TEXT PRIMARY KEY,
            credential_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS commands (
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            idempotency_key TEXT NOT NULL,
            operation TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            command_id TEXT,
            expected_version INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'applied',
            attempt INTEGER NOT NULL DEFAULT 0,
            lease_until TEXT,
            fencing_token INTEGER NOT NULL DEFAULT 0,
            worker_id TEXT,
            request_json TEXT NOT NULL DEFAULT '{}',
            receipt_json TEXT,
            last_error_json TEXT,
            created_at TEXT,
            updated_at TEXT,
            PRIMARY KEY (run_id, idempotency_key)
        );
        CREATE TABLE IF NOT EXISTS trace (
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            seq INTEGER NOT NULL,
            event_json TEXT NOT NULL,
            PRIMARY KEY (run_id, seq)
        );
        CREATE TABLE IF NOT EXISTS candidate_sets (
            candidate_set_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            snapshot_version INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            profile_version TEXT NOT NULL,
            candidate_ids_json TEXT NOT NULL,
            candidate_set_hash TEXT NOT NULL,
            omissions_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('valid', 'invalidated', 'consumed')),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candidates (
            candidate_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            candidate_set_id TEXT REFERENCES candidate_sets(candidate_set_id),
            snapshot_version INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            profile_version TEXT NOT NULL,
            candidate_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('valid', 'invalidated', 'consumed')),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decision_quotes (
            decision_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            snapshot_version INTEGER NOT NULL,
            cursor INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            candidate_set_id TEXT REFERENCES candidate_sets(candidate_set_id),
            candidate_set_hash TEXT NOT NULL,
            candidate_hash TEXT NOT NULL,
            candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
            status TEXT NOT NULL CHECK (status IN ('issued', 'committed', 'invalidated')),
            step_idempotency_key TEXT,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, snapshot_version, cursor, candidate_set_hash)
        );
        CREATE INDEX IF NOT EXISTS session_credentials_expiration ON session_credentials(expires_at);
        CREATE INDEX IF NOT EXISTS candidate_sets_for_run ON candidate_sets(run_id, snapshot_version);
        CREATE INDEX IF NOT EXISTS candidates_for_run ON candidates(run_id, snapshot_version);
        CREATE INDEX IF NOT EXISTS decision_quotes_for_run ON decision_quotes(run_id, snapshot_version, cursor, status);
        """
        for statement in statements.split(";"):
            if statement.strip():
                connection.execute(statement)

    def _postgres_migration_2(self, connection) -> None:
        command_additions = {
            "command_id": "TEXT",
            "expected_version": "INTEGER NOT NULL DEFAULT 0",
            "status": "TEXT NOT NULL DEFAULT 'applied'",
            "attempt": "INTEGER NOT NULL DEFAULT 0",
            "lease_until": "TEXT",
            "fencing_token": "INTEGER NOT NULL DEFAULT 0",
            "worker_id": "TEXT",
            "request_json": "TEXT NOT NULL DEFAULT '{}'",
            "receipt_json": "TEXT",
            "last_error_json": "TEXT",
            "created_at": "TEXT",
            "updated_at": "TEXT",
        }
        for name, definition in command_additions.items():
            connection.execute(
                f"ALTER TABLE commands ADD COLUMN IF NOT EXISTS {name} {definition}"
            )
        migration_time = datetime.now(timezone.utc).isoformat()
        command_rows = connection.execute(
            "SELECT * FROM commands WHERE command_id IS NULL OR created_at IS NULL "
            "OR updated_at IS NULL OR (status = 'applied' AND receipt_json IS NULL)"
        ).fetchall()
        for command in command_rows:
            command_id = command["command_id"] or str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"swapgrid-command:{command['run_id']}:{command['operation']}:{command['idempotency_key']}",
            ))
            response = json.loads(command["response_json"])
            response_version = response.get("snapshot_version") if isinstance(response, dict) else None
            expected_version = command["expected_version"]
            if expected_version == 0 and isinstance(response_version, int) and response_version > 0:
                expected_version = response_version - 1
            receipt_json = command["receipt_json"]
            if receipt_json is None and command["status"] == "applied":
                receipt_json = command["response_json"]
            created_at = command["created_at"] or migration_time
            updated_at = command["updated_at"] or created_at
            connection.execute(
                "UPDATE commands SET command_id = ?, expected_version = ?, request_json = ?, "
                "receipt_json = ?, created_at = ?, updated_at = ?, attempt = CASE WHEN attempt = 0 "
                "AND status = 'applied' THEN 1 ELSE attempt END WHERE run_id = ? AND idempotency_key = ?",
                (command_id, expected_version, command["request_json"] or "{}", receipt_json,
                 created_at, updated_at, command["run_id"], command["idempotency_key"]),
            )
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS commands_by_id ON commands(command_id)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS commands_for_run_status ON commands(run_id, status, updated_at)"
        )

    def _postgres_migration_3(self, connection) -> None:
        connection.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS session_id TEXT")
        connection.execute(
            "ALTER TABLE candidates ADD COLUMN IF NOT EXISTS candidate_set_id TEXT "
            "REFERENCES candidate_sets(candidate_set_id)"
        )
        connection.execute(
            "ALTER TABLE decision_quotes ADD COLUMN IF NOT EXISTS candidate_set_id TEXT "
            "REFERENCES candidate_sets(candidate_set_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_for_session_created ON runs(session_id, created_at DESC)"
        )
        legacy_candidates = connection.execute(
            "SELECT candidate_id, run_id, snapshot_version, input_hash, profile_version, "
            "candidate_json, status, created_at FROM candidates WHERE candidate_set_id IS NULL"
        ).fetchall()
        for candidate in legacy_candidates:
            set_id = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"swapgrid-candidate-set:{candidate['run_id']}:{candidate['candidate_id']}",
            ))
            candidate_ids = [candidate["candidate_id"]]
            candidate_hashes = {
                candidate["candidate_id"]: _candidate_digest(candidate["candidate_json"]),
            }
            set_hash = _decision_candidate_set_hash(
                set_id, int(candidate["snapshot_version"]),
                candidate["input_hash"], candidate_ids, candidate_hashes,
            )
            connection.execute(
                "INSERT INTO candidate_sets "
                "(candidate_set_id, run_id, snapshot_version, input_hash, profile_version, "
                "candidate_ids_json, candidate_set_hash, omissions_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?) ON CONFLICT DO NOTHING",
                (set_id, candidate["run_id"], candidate["snapshot_version"],
                 candidate["input_hash"], candidate["profile_version"],
                 _json(candidate_ids), set_hash, candidate["status"], candidate["created_at"]),
            )
            connection.execute(
                "UPDATE candidates SET candidate_set_id = ? WHERE candidate_id = ?",
                (set_id, candidate["candidate_id"]),
            )
        connection.execute(
            "UPDATE decision_quotes SET candidate_set_id = "
            "(SELECT candidate_set_id FROM candidates "
            " WHERE candidates.candidate_id = decision_quotes.candidate_id) "
            "WHERE candidate_set_id IS NULL"
        )
        connection.execute(
            "UPDATE decision_quotes SET status = 'invalidated' WHERE status = 'issued'"
        )

    @staticmethod
    def _postgres_migration_4(connection) -> None:
        statements = """
        CREATE TABLE IF NOT EXISTS evaluation_rounds (
            round_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            snapshot_version INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('running', 'retry', 'complete', 'stale')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (run_id, snapshot_version, input_hash)
        );
        CREATE INDEX IF NOT EXISTS evaluation_rounds_for_run
            ON evaluation_rounds(run_id, snapshot_version, created_at DESC);
        CREATE TABLE IF NOT EXISTS evaluation_briefs (
            round_id TEXT NOT NULL REFERENCES evaluation_rounds(round_id),
            role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity')),
            status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry', 'completed', 'stale')),
            role_input_hash TEXT,
            brief_json TEXT,
            failure_code TEXT CHECK (failure_code IS NULL OR failure_code IN (
                'provider_disabled', 'secret_missing', 'eligibility_unconfirmed',
                'provider_unavailable', 'invalid_response', 'invalid_snapshot', 'snapshot_changed'
            )),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (round_id, role),
            CHECK ((status = 'completed' AND brief_json IS NOT NULL) OR
                   (status <> 'completed' AND brief_json IS NULL))
        );
        CREATE INDEX IF NOT EXISTS evaluation_briefs_for_status
            ON evaluation_briefs(round_id, status, role);
        """
        for statement in statements.split(";"):
            if statement.strip():
                connection.execute(statement)

    @staticmethod
    def _postgres_migration_5(connection) -> None:
        connection.execute(
            "ALTER TABLE evaluation_briefs ADD COLUMN IF NOT EXISTS "
            "attempt INTEGER NOT NULL DEFAULT 0"
        )
        connection.execute(
            "ALTER TABLE evaluation_briefs ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ"
        )
        connection.execute(
            "ALTER TABLE evaluation_briefs ADD COLUMN IF NOT EXISTS "
            "fencing_token BIGINT NOT NULL DEFAULT 0"
        )
        connection.execute(
            "ALTER TABLE evaluation_briefs ADD COLUMN IF NOT EXISTS worker_id TEXT"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS evaluation_briefs_for_lease "
            "ON evaluation_briefs(round_id, status, lease_until)"
        )

    @staticmethod
    def _postgres_migration_6(connection) -> None:
        connection.execute(
            "ALTER TABLE evaluation_briefs DROP CONSTRAINT IF EXISTS evaluation_briefs_role_check"
        )
        connection.execute(
            "ALTER TABLE evaluation_briefs ADD CONSTRAINT evaluation_briefs_role_check "
            "CHECK (role IN ('market', 'service', 'health_capacity', 'decision'))"
        )
        migration_time = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "INSERT INTO evaluation_briefs "
            "(round_id, role, status, role_input_hash, brief_json, failure_code, updated_at) "
            "SELECT round_id, 'decision', "
            "CASE WHEN status = 'stale' THEN 'stale' ELSE 'pending' END, "
            "NULL, NULL, CASE WHEN status = 'stale' THEN 'snapshot_changed' ELSE NULL END, ? "
            "FROM evaluation_rounds ON CONFLICT (round_id, role) DO NOTHING",
            (migration_time,),
        )
        connection.execute(
            "UPDATE evaluation_rounds SET status = 'retry', updated_at = ? "
            "WHERE status = 'complete' AND EXISTS ("
            "SELECT 1 FROM evaluation_briefs WHERE evaluation_briefs.round_id = evaluation_rounds.round_id "
            "AND role = 'decision' AND status != 'completed')",
            (migration_time,),
        )

    @staticmethod
    def _postgres_migration_7(connection) -> None:
        connection.execute(
            "ALTER TABLE evaluation_rounds ADD COLUMN IF NOT EXISTS routing_deadline_at TIMESTAMPTZ"
        )
        connection.execute(
            "UPDATE evaluation_rounds SET routing_deadline_at = created_at::timestamptz + INTERVAL '12 seconds' "
            "WHERE routing_deadline_at IS NULL"
        )
        statements = """
        CREATE TABLE IF NOT EXISTS model_routing_budgets (
            budget_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            input_version INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            deadline_at TIMESTAMPTZ NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS live_round_reservations (
            budget_id TEXT PRIMARY KEY REFERENCES model_routing_budgets(budget_id),
            session_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        );
        CREATE INDEX IF NOT EXISTS live_round_reservations_for_session
            ON live_round_reservations(session_id, created_at);
        CREATE TABLE IF NOT EXISTS model_session_quota_locks (
            session_id TEXT PRIMARY KEY,
            updated_at TIMESTAMPTZ NOT NULL
        );
        CREATE TABLE IF NOT EXISTS live_round_slots (
            slot INTEGER PRIMARY KEY CHECK (slot IN (0, 1)),
            budget_id TEXT,
            expires_at TIMESTAMPTZ
        );
        INSERT INTO live_round_slots(slot) VALUES (0) ON CONFLICT DO NOTHING;
        INSERT INTO live_round_slots(slot) VALUES (1) ON CONFLICT DO NOTHING;
        CREATE TABLE IF NOT EXISTS model_daily_quotas (
            quota_day TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS model_provider_daily_quotas (
            quota_day TEXT NOT NULL,
            provider TEXT NOT NULL CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (quota_day, provider)
        );
        CREATE TABLE IF NOT EXISTS model_provider_attempts (
            budget_id TEXT NOT NULL REFERENCES model_routing_budgets(budget_id),
            attempt_index INTEGER NOT NULL,
            attempt_id TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
            task_id TEXT NOT NULL,
            provider TEXT NOT NULL CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
            model TEXT NOT NULL,
            attempt_kind TEXT NOT NULL CHECK (attempt_kind IN ('initial', 'fallback', 'continuation', 'probe')),
            status TEXT NOT NULL CHECK (status IN (
                'started', 'validated', 'rate_limited', 'auth_error', 'timeout',
            'transport_error', 'server_error', 'invalid_response', 'deadline_exceeded',
            'model_unavailable'
            )),
            reserved_at TIMESTAMPTZ NOT NULL,
            finished_at TIMESTAMPTZ,
            latency_ms INTEGER,
            usage_json TEXT,
            PRIMARY KEY (budget_id, attempt_index)
        );
        CREATE INDEX IF NOT EXISTS model_provider_attempts_for_day
            ON model_provider_attempts(reserved_at, provider);
        CREATE TABLE IF NOT EXISTS model_role_continuations (
            budget_id TEXT NOT NULL REFERENCES model_routing_budgets(budget_id),
            role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity', 'decision')),
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (budget_id, role)
        );
        CREATE TABLE IF NOT EXISTS model_provider_state (
            provider TEXT PRIMARY KEY CHECK (provider IN ('groq', 'cloudflare', 'gemini')),
            disabled INTEGER NOT NULL DEFAULT 0,
            cooldown_until TIMESTAMPTZ,
            probe_lease_until TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL,
            alert_code TEXT,
            alert_at TIMESTAMPTZ
        );
        CREATE TABLE IF NOT EXISTS model_route_alerts (
            alert_id BIGSERIAL PRIMARY KEY,
            provider TEXT NOT NULL,
            code TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        );
        INSERT INTO model_provider_state(provider, updated_at) VALUES
            ('groq', CURRENT_TIMESTAMP), ('cloudflare', CURRENT_TIMESTAMP), ('gemini', CURRENT_TIMESTAMP)
            ON CONFLICT DO NOTHING;
        """
        for statement in statements.split(";"):
            if statement.strip():
                connection.execute(statement)

    def readiness_info(self) -> dict[str, object] | None:
        if self.initialization_error is not None:
            try:
                self.initialize()
            except Exception:
                return None
        try:
            with self.connection() as connection:
                if self.profile == "postgres":
                    version_num = int(connection.execute("SHOW server_version_num").fetchone()[0])
                    if version_num < 140000:
                        return None
                    database_version = str(connection.execute("SHOW server_version").fetchone()[0])
                else:
                    database_version = str(connection.execute("SELECT sqlite_version()").fetchone()[0])
                    try:
                        sqlite_version = tuple(int(part) for part in database_version.split(".")[:3])
                    except ValueError:
                        return None
                    if sqlite_version < (3, 24, 0):
                        return None

                versions = {
                    int(row["version"])
                    for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
                }
                if versions != set(range(1, SCHEMA_VERSION + 1)):
                    return None
                for table in (
                    "runs", "commands", "trace", "candidate_sets", "candidates",
                    "decision_quotes", "session_credentials", "evaluation_rounds", "evaluation_briefs",
                    "model_routing_budgets", "live_round_reservations", "live_round_slots",
                    "model_session_quota_locks",
                    "model_daily_quotas", "model_provider_daily_quotas", "model_provider_attempts",
                    "model_role_continuations", "model_provider_state", "model_route_alerts",
                ):
                    connection.execute(f"SELECT 1 FROM {table} LIMIT 0")

                if self.profile == "postgres":
                    columns = lambda table: {
                        row["column_name"] for row in connection.execute(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = current_schema() AND table_name = ?",
                            (table,),
                        ).fetchall()
                    }
                else:
                    columns = lambda table: {
                        row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
                    }
                command_columns = columns("commands")
                if not {
                    "command_id", "expected_version", "status", "attempt", "lease_until",
                    "fencing_token", "request_json", "receipt_json", "created_at", "updated_at",
                }.issubset(command_columns):
                    return None
                if "session_id" not in columns("runs"):
                    return None
                if "routing_deadline_at" not in columns("evaluation_rounds"):
                    return None
                if "candidate_set_id" not in columns("candidates"):
                    return None
                if "candidate_set_id" not in columns("decision_quotes"):
                    return None
                if not {"round_id", "run_id", "snapshot_version", "input_hash", "status"}.issubset(
                    columns("evaluation_rounds")
                ):
                    return None
                if not {"round_id", "role", "status", "brief_json"}.issubset(
                    columns("evaluation_briefs")
                ):
                    return None
                if not {
                    "attempt", "lease_until", "fencing_token", "worker_id",
                }.issubset(columns("evaluation_briefs")):
                    return None
                return {
                    "status": "ready",
                    "profile": self.profile,
                    "database_version": database_version,
                    "schema_version": SCHEMA_VERSION,
                }
        except Exception:
            return None

    def ready(self) -> bool:
        return self.readiness_info() is not None

    def enqueue_command(self, run_id: str, operation: str, idempotency_key: str,
                        expected_version: int, request_data: dict[str, object]) -> tuple[sqlite3.Row, bool]:
        request_json = _json(request_data)
        request_hash = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as connection:
            _row_or_404(connection, run_id)
            command_id = str(uuid.uuid4())
            accepted = {"command_id": command_id, "run_id": run_id, "status": "pending"}
            connection.execute(
                "INSERT INTO commands (run_id, idempotency_key, operation, request_hash, status_code, "
                "response_json, command_id, expected_version, status, attempt, lease_until, fencing_token, "
                "worker_id, request_json, receipt_json, last_error_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 202, ?, ?, ?, 'pending', 0, NULL, 0, NULL, ?, NULL, NULL, ?, ?) "
                "ON CONFLICT(run_id, idempotency_key) DO NOTHING",
                (run_id, idempotency_key, operation, request_hash, _json(accepted), command_id,
                 expected_version, request_json, now, now),
            )
            row = connection.execute(
                "SELECT * FROM commands WHERE run_id = ? AND idempotency_key = ?",
                (run_id, idempotency_key),
            ).fetchone()
            assert row is not None
            if row["operation"] != operation or row["request_hash"] != request_hash:
                raise ApiError(
                    409, "idempotency_conflict",
                    "Idempotency key was already used for a different request.",
                )
            return row, row["command_id"] == command_id

    def command_for_run(self, run_id: str, command_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            _row_or_404(connection, run_id)
            return connection.execute(
                "SELECT * FROM commands WHERE run_id = ? AND command_id = ?",
                (run_id, command_id),
            ).fetchone()

    def claim_command(self, command_id: str) -> sqlite3.Row | None:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        with self.transaction() as connection:
            lease_until = (now_dt + timedelta(seconds=COMMAND_LEASE_SECONDS)).isoformat()
            changed = connection.execute(
                "UPDATE commands SET status = 'running', attempt = attempt + 1, "
                "fencing_token = fencing_token + 1, lease_until = ?, worker_id = ?, "
                "last_error_json = NULL, updated_at = ? WHERE command_id = ? "
                "AND status NOT IN ('applied', 'rejected') "
                "AND (status != 'running' OR lease_until IS NULL OR lease_until <= ?)",
                (lease_until, self.instance_id, now, command_id, now),
            )
            if changed.rowcount != 1:
                return None
            return connection.execute(
                "SELECT * FROM commands WHERE command_id = ?", (command_id,)
            ).fetchone()

    def mark_command_rejected(self, command_id: str, fencing_token: int,
                              error: ApiError) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as connection:
            statement = (
                "SELECT run_id FROM commands WHERE command_id = ? AND status = 'running' "
                "AND fencing_token = ? AND lease_until > ?"
            )
            if getattr(connection, "dialect", "sqlite") == "postgres":
                statement += " FOR UPDATE"
            row = connection.execute(statement, (command_id, fencing_token, now)).fetchone()
            if row is None:
                return False
            receipt = {
                "code": error.code,
                "message": error.message,
                "retryable": False,
                "correlation_id": command_id,
            }
            encoded = _json(receipt)
            changed = connection.execute(
                "UPDATE commands SET status = 'rejected', status_code = ?, response_json = ?, "
                "receipt_json = ?, lease_until = NULL, worker_id = NULL, last_error_json = NULL, updated_at = ? "
                "WHERE command_id = ? AND fencing_token = ? AND status = 'running' AND lease_until > ?",
                (error.status, encoded, encoded, now, command_id, fencing_token, now),
            ).rowcount
            return changed == 1

    def mark_command_retry(self, command_id: str, fencing_token: int,
                           message: str = "Command processing was interrupted; retry is safe.") -> bool:
        now = datetime.now(timezone.utc).isoformat()
        receipt = {
            "code": "command_interrupted",
            "message": message,
            "retryable": True,
            "correlation_id": command_id,
        }
        with self.transaction() as connection:
            changed = connection.execute(
                "UPDATE commands SET status = 'retry', status_code = 503, response_json = ?, "
                "receipt_json = NULL, last_error_json = ?, lease_until = NULL, worker_id = NULL, updated_at = ? "
                "WHERE command_id = ? AND fencing_token = ? AND status = 'running'",
                (_json(receipt), _json(receipt), now, command_id, fencing_token),
            ).rowcount
            return changed == 1


def _trace(connection: sqlite3.Connection, run_id: str, kind: str,
           version: int, details: dict[str, object]) -> dict[str, object]:
    # PostgreSQL serializes sequence allocation on the owning run row.
    _row_or_404(connection, run_id, for_update=True)
    seq = connection.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM trace WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    item = {
        "seq": seq,
        "type": kind,
        "snapshot_version": version,
        "at": datetime.now(timezone.utc).isoformat(),
        "details": details,
    }
    connection.execute(
        "INSERT INTO trace(run_id, seq, event_json) VALUES (?, ?, ?)",
        (run_id, seq, _json(item)),
    )
    return item


def _row_or_404(connection: sqlite3.Connection, run_id: str,
                *, for_update: bool = False) -> sqlite3.Row:
    statement = "SELECT * FROM runs WHERE run_id = ?"
    if for_update and getattr(connection, "dialect", "sqlite") == "postgres":
        statement += " FOR UPDATE"
    row = connection.execute(statement, (run_id,)).fetchone()
    if row is None:
        raise ApiError(404, "run_not_found", "Run not found.")
    return row


def _cached_command(connection: sqlite3.Connection, run_id: str, operation: str,
                    key: str, request_hash: str) -> tuple[int, dict[str, object]] | None:
    row = connection.execute(
        "SELECT operation, request_hash, status_code, response_json, receipt_json, status FROM commands "
        "WHERE run_id = ? AND idempotency_key = ?", (run_id, key)
    ).fetchone()
    if row is None:
        return None
    if row["operation"] != operation or row["request_hash"] != request_hash:
        raise ApiError(409, "idempotency_conflict", "Idempotency key was already used for a different request.")
    if row["status"] not in {"applied", "rejected"}:
        return None
    receipt = row["receipt_json"] or row["response_json"]
    return row["status_code"], json.loads(receipt)


def _save_command(connection: sqlite3.Connection, run_id: str, operation: str,
                  key: str, request_hash: str, status: int,
                  response: dict[str, object]) -> None:
    connection.execute(
        "INSERT INTO commands(run_id, idempotency_key, operation, request_hash, status_code, response_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, key, operation, request_hash, status, _json(response)),
    )


def _command_public(row: sqlite3.Row) -> dict[str, object]:
    return {
        "command_id": row["command_id"],
        "run_id": row["run_id"],
        "operation": row["operation"],
        "idempotency_key": row["idempotency_key"],
        "request_hash": row["request_hash"],
        "expected_version": row["expected_version"],
        "status": row["status"],
        "attempt": row["attempt"],
        "lease_until": row["lease_until"],
        "fencing_token": row["fencing_token"],
        "receipt_status_code": row["status_code"] if row["status"] in {"applied", "rejected"} else None,
        "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
        "last_error": json.loads(row["last_error_json"]) if row["last_error_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _command_needs_worker(row: sqlite3.Row) -> bool:
    if row["status"] in {"pending", "retry"}:
        return True
    if row["status"] != "running" or not row["lease_until"]:
        return False
    return row["lease_until"] <= datetime.now(timezone.utc).isoformat()


def _assert_command_lease(connection: sqlite3.Connection, command_id: str,
                           fencing_token: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    statement = (
        "SELECT 1 FROM commands WHERE command_id = ? AND status = 'running' "
        "AND fencing_token = ? AND lease_until > ?"
    )
    if getattr(connection, "dialect", "sqlite") == "postgres":
        statement += " FOR UPDATE"
    row = connection.execute(statement, (command_id, fencing_token, now)).fetchone()
    if row is None:
        raise CommandLeaseLost()


def _complete_command(connection: sqlite3.Connection, command_id: str,
                      fencing_token: int, status_code: int,
                      receipt: dict[str, object]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    encoded = _json(receipt)
    changed = connection.execute(
        "UPDATE commands SET status = 'applied', status_code = ?, response_json = ?, "
        "receipt_json = ?, last_error_json = NULL, lease_until = NULL, worker_id = NULL, updated_at = ? "
        "WHERE command_id = ? AND status = 'running' AND fencing_token = ? AND lease_until > ?",
        (status_code, encoded, encoded, now, command_id, fencing_token, now),
    ).rowcount
    if changed != 1:
        raise CommandLeaseLost()


def _error_response(request: Request, status: int, code: str, message: str,
                    retryable: bool = False,
                    details: dict[str, object] | None = None) -> JSONResponse:
    payload: dict[str, object] = {
        "code": code,
        "message": message,
        "retryable": retryable,
        "correlation_id": getattr(request.state, "correlation_id", str(uuid.uuid4())),
    }
    if details is not None:
        payload["details"] = details
    return JSONResponse(
        status_code=status,
        content=payload,
    )


def create_app(db_path: Path | None = None,
               market_completion: MarketCompletion | None = None,
               service_completion: MarketCompletion | None = None, *,
               app_profile: str | None = None,
               database_url: str | None = None,
               provider_transport: Callable[..., object] | None = None,
               runtime_mode: str | None = None,
               public_host: str | None = None,
               web_origins: list[str] | None = None,
               trusted_loopback_peers: list[str] | None = None,
               static_dir: Path | None = None) -> FastAPI:
    configured_runtime_mode = (
        runtime_mode if runtime_mode is not None else os.environ.get("APP_RUNTIME_MODE", "loopback")
    ).strip().lower()
    if configured_runtime_mode not in {"loopback", "hosted"}:
        raise ValueError("APP_RUNTIME_MODE must be 'loopback' or 'hosted'.")
    hosted_public_host = None
    if configured_runtime_mode == "hosted":
        hosted_public_host = _validated_public_host(
            public_host if public_host is not None else os.environ.get("APP_PUBLIC_HOST")
        )
        allowed_origins = [f"https://{hosted_public_host}"]
    else:
        origin_values = web_origins
        if origin_values is None and "LOCAL_WEB_ORIGINS" in os.environ:
            origin_values = os.environ["LOCAL_WEB_ORIGINS"].split(",")
        allowed_origins = _validated_origin_list(
            origin_values if origin_values is not None else LOCAL_WEB_ORIGINS
        )
    loopback_trusted_peers = _validated_loopback_trusted_peers(trusted_loopback_peers)

    if db_path is not None and app_profile is None and database_url is None:
        profile = "sqlite"
        configured_database_url = None
    else:
        profile = (app_profile or os.environ.get("APP_PROFILE", "sqlite")).strip().lower()
        configured_database_url = (
            database_url if database_url is not None else os.environ.get("DATABASE_URL")
        )
    path = db_path or (Path.home() / ".swapgrid-desk" / "runs.sqlite3")
    store = Store(
        path if profile in {"sqlite", ""} else None,
        profile=profile or "sqlite",
        database_url=configured_database_url,
    )
    configured_static_dir = static_dir
    if configured_static_dir is None:
        configured_static_dir = Path(
            os.environ.get("WEB_DIST_DIR", Path(__file__).resolve().parent / "apps" / "web" / "dist")
        )
    provider_router = ProviderRouter(transport=provider_transport, timeout_seconds=12.0)

    def make_routing_context(
        budget_id: str,
        session_id: str,
        input_version: int,
        input_hash: str,
        created_at: str,
        deadline_at: str,
    ) -> RoundRoutingContext:
        limits = live_routing_limits()
        store.ensure_model_routing_budget(
            budget_id, session_id, input_version, input_hash, created_at, deadline_at,
        )
        return RoundRoutingContext(
            store=store,
            budget_id=budget_id,
            session_id=session_id,
            snapshot_version=input_version,
            round_input_hash=input_hash,
            deadline_at=deadline_at,
            limits=limits,
        )

    def standalone_routing_context(
        session_id: str, run_id: str, role: str, payload: dict[str, object], request_id: str,
    ) -> RoundRoutingContext:
        created = datetime.now(timezone.utc)
        limits = live_routing_limits()
        deadline = created + timedelta(seconds=float(limits["deadline_seconds"]))
        version = int(payload["snapshot_version"])
        digest = str(payload["input_hash"])
        budget_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"swapgrid-single-assessment:{request_id}:{session_id}:{run_id}:{role}:{version}:{digest}",
        ))
        return make_routing_context(
            budget_id, session_id, version, digest, created.isoformat(), deadline.isoformat(),
        )
    def complete_market(
        payload: dict[str, object],
        schema: dict[str, object],
        validate_response: Callable[[str], object],
        deterministic_fallback: Callable[[], str],
    ) -> str | ProviderCompletion | DeterministicAssessmentCompletion:
        if market_completion is not None:
            return market_completion(payload, schema)
        return _routed_completion(
            provider_router, "market", payload, schema, MARKET_SYSTEM_PROMPT, validate_response,
            deterministic_fallback,
        )

    def complete_service(
        payload: dict[str, object],
        schema: dict[str, object],
        validate_response: Callable[[str], object],
        deterministic_fallback: Callable[[], str],
    ) -> str | ProviderCompletion | DeterministicAssessmentCompletion:
        if service_completion is not None:
            return service_completion(payload, schema)
        return _routed_completion(
            provider_router, "service", payload, schema, SERVICE_SYSTEM_PROMPT, validate_response,
            deterministic_fallback,
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            store.initialize()
        except Exception:
            # Keep health/readiness available during a database outage or an incompatible schema.
            # Data operations still use only the configured database and fail closed.
            pass
        yield

    app = FastAPI(title="SwapGrid Desk API", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    @app.middleware("http")
    async def loopback_only(request: Request, call_next):
        request.state.correlation_id = str(uuid.uuid4())
        if configured_runtime_mode == "hosted":
            if request.url.hostname is None or request.url.hostname.lower() != hosted_public_host:
                return _error_response(request, 421, "host_not_allowed", "This host is not configured for the service.")
            origin = request.headers.get("origin")
            if origin is not None and origin.rstrip("/") != f"https://{hosted_public_host}":
                return _error_response(request, 403, "origin_not_allowed", "This origin is not configured for the service.")
        else:
            client_host = request.client.host if request.client else ""
            try:
                client_address = ipaddress.ip_address(client_host)
                allowed = client_address.is_loopback or client_address in loopback_trusted_peers
            except ValueError:
                allowed = False
            if not allowed:
                return _error_response(request, 403, "loopback_only", "This API accepts loopback requests only.")
        if request.method == "OPTIONS":
            return await call_next(request)
        if (store.initialization_error is not None
                and request.url.path not in {"/healthz", "/readyz"}):
            return _error_response(
                request, 503, "storage_unavailable",
                "Run storage is unavailable or has an incompatible schema.", True,
            )

        new_session = False
        session_token: str | None = None
        if request.url.path.startswith("/v1/"):
            now = datetime.now(timezone.utc)
            session_token = request.cookies.get(SESSION_COOKIE_NAME)
            session = store.session_for_token(session_token, now.isoformat())
            new_session = session is None
            if new_session:
                session_token = secrets.token_urlsafe(32)
                session_id = str(uuid.uuid4())
                expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
                store.create_session(session_id, session_token, now.isoformat(), expires_at.isoformat())
            else:
                session_id = session[0]
            request.state.session_id = session_id

            run_path = request.url.path.split("/")
            if len(run_path) >= 4 and run_path[1:3] == ["v1", "runs"]:
                try:
                    run_id = str(uuid.UUID(run_path[3]))
                except ValueError:
                    run_id = None
                if run_id is not None:
                    with store.connection() as connection:
                        owned_run = connection.execute(
                            "SELECT 1 FROM runs WHERE run_id = ? AND session_id = ?",
                            (run_id, session_id),
                        ).fetchone()
                    if owned_run is None:
                        response = _error_response(request, 404, "run_not_found", "Run not found.")
                        if new_session:
                            response.set_cookie(
                                key=SESSION_COOKIE_NAME,
                                value=session_token,
                                max_age=SESSION_TTL_SECONDS,
                                httponly=True,
                                secure=configured_runtime_mode == "hosted" or request.url.scheme == "https",
                                samesite="lax",
                                path="/",
                            )
                        return response

        response = await call_next(request)
        if new_session and session_token is not None:
            response.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=session_token,
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                secure=configured_runtime_mode == "hosted" or request.url.scheme == "https",
                samesite="lax",
                path="/",
            )
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
        allow_credentials=True,
    )
    if hosted_public_host is not None:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=[hosted_public_host])

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, error: ApiError):
        return _error_response(
            request, error.status, error.code, error.message, error.retryable,
            error.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, _: RequestValidationError):
        return _error_response(request, 422, "invalid_request", "Request fields or types are invalid.")

    @app.exception_handler(sqlite3.Error)
    async def database_error_handler(request: Request, _: sqlite3.Error):
        return _error_response(request, 503, "storage_unavailable", "Run storage is unavailable.", True)

    try:
        import psycopg
    except ImportError:
        psycopg = None
    if psycopg is not None:
        app.add_exception_handler(psycopg.Error, database_error_handler)

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, _: Exception):
        return _error_response(request, 500, "internal_error", "The request could not be completed.")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        readiness = store.readiness_info()
        if readiness is None:
            raise ApiError(503, "not_ready", "Run storage is unavailable or has an incompatible schema.", True)
        return readiness

    @app.get("/v1/scenarios")
    def scenarios():
        return {
            "items": [{
                "id": SCENARIO_ID,
                "version": SCENARIO_VERSION,
                "summary": "Synthetic Appendix A battery dispatch; 24-hour replay at 15-minute intervals.",
                "pack_count": 3,
                "max_events_per_run": MAX_EVENTS,
                "replay_intervals": REPLAY_INTERVALS,
                "interval_minutes": APPENDIX_A_MPC_PROFILE.interval_minutes,
                "mpc_horizon_intervals": HORIZON_STEPS,
                "mpc_tariff_profile": asdict(APPENDIX_A_MPC_PROFILE),
            }]
        }

    @app.post("/v1/benchmarks/policy-comparison")
    def policy_comparison():
        return _policy_benchmark()

    @app.post("/v1/runs", status_code=201)
    def create_run(body: CreateRunRequest, request: Request):
        run_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        state = _initial_state()
        with store.transaction() as connection:
            connection.execute(
                "INSERT INTO runs(run_id, scenario_id, scenario_version, snapshot_version, state_json, created_at, session_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, body.scenario_id, body.version, 0, _json(state), now, request.state.session_id),
            )
            _trace(connection, run_id, "run.created", 0, {
                "scenario_id": body.scenario_id,
                "cursor": 0,
                "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, 0),
                "tariff_profile_version": APPENDIX_A_MPC_PROFILE.version,
            })
        return {
            "run_id": run_id,
            "scenario_id": body.scenario_id,
            "scenario_version": body.version,
            "mode": "baseline",
            "strategy": BASELINE_STRATEGY,
            "status": "open",
            "snapshot_version": 0,
            "cursor": 0,
            "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, 0),
            "step_hours": state["settings"]["step_hours"],  # type: ignore[index]
        }

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: uuid.UUID):
        with store.connection() as connection:
            return _run_view(_row_or_404(connection, str(run_id)))

    @app.post("/v1/runs/{run_id}/market-assessment")
    def assess_market(run_id: uuid.UUID, request: Request, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            payload, allowed_evidence_ids, has_market_data = _market_assessment_input(row)
        if not has_market_data:
            return _unavailable_market_assessment(payload, "no_market_data")
        risk_evidence = _market_risk_evidence(payload)
        allowed_risk_codes = [code for code in MARKET_RISK_CODES if code in risk_evidence]
        routing = standalone_routing_context(
            str(request.state.session_id), run_key, "market", payload,
            str(request.state.correlation_id),
        )
        try:
            token = _ACTIVE_ROUTING_CONTEXT.set(routing)
            try:
                completion = complete_market(
                    payload,
                    _market_response_schema(allowed_evidence_ids, allowed_risk_codes),
                    lambda raw: _validated_market_assessment(
                        raw, payload, allowed_evidence_ids, risk_evidence,
                    ),
                    lambda: _deterministic_market_assessment(
                        payload, allowed_evidence_ids, risk_evidence,
                    ),
                )
            finally:
                _ACTIVE_ROUTING_CONTEXT.reset(token)
                store.release_live_round(routing.budget_id, evaluation_round=False)
            raw, provider, model, availability, fallback_reason = _completion_details(completion)
        except MarketProviderError as error:
            reason = error.reason
        except Exception:
            reason = "provider_unavailable"
        else:
            reason = ""
        if reason:
            with store.connection() as connection:
                current, _, _ = _market_assessment_input(_row_or_404(connection, run_key))
            if current["snapshot_version"] != payload["snapshot_version"] or current["input_hash"] != payload["input_hash"]:
                return _unavailable_market_assessment(payload, "snapshot_changed")
            return _unavailable_market_assessment(payload, reason)
        try:
            assessment = _validated_market_assessment(
                raw, payload, allowed_evidence_ids, risk_evidence,
            )
        except Exception:
            return _unavailable_market_assessment(payload, "invalid_response")
        with store.connection() as connection:
            current, _, _ = _market_assessment_input(_row_or_404(connection, run_key))
        if current["snapshot_version"] != payload["snapshot_version"] or current["input_hash"] != payload["input_hash"]:
            return _unavailable_market_assessment(payload, "snapshot_changed")
        return MarketAssessmentResponse(
            **assessment.model_dump(),
            availability=availability,
            provider=provider,
            model=model,
            unavailable_reason=None,
            fallback_reason=fallback_reason,
        ).model_dump()

    @app.post("/v1/runs/{run_id}/service-assessment")
    def assess_service(run_id: uuid.UUID, request: Request, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            payload, allowed_evidence_ids, risk_evidence = _service_assessment_input(row)
        routing = standalone_routing_context(
            str(request.state.session_id), run_key, "service", payload,
            str(request.state.correlation_id),
        )
        try:
            token = _ACTIVE_ROUTING_CONTEXT.set(routing)
            try:
                completion = complete_service(
                    payload,
                    _service_response_schema(allowed_evidence_ids),
                    lambda raw: _validated_service_assessment(
                        raw, payload, allowed_evidence_ids, risk_evidence,
                    ),
                    lambda: _deterministic_service_assessment(payload, allowed_evidence_ids, risk_evidence),
                )
            finally:
                _ACTIVE_ROUTING_CONTEXT.reset(token)
                store.release_live_round(routing.budget_id, evaluation_round=False)
            raw, provider, model, availability, fallback_reason = _completion_details(completion)
        except MarketProviderError as error:
            reason = error.reason
        except Exception:
            reason = "provider_unavailable"
        else:
            reason = ""
        if reason:
            with store.connection() as connection:
                current, _, _ = _service_assessment_input(_row_or_404(connection, run_key))
            if current["snapshot_version"] != payload["snapshot_version"] or current["input_hash"] != payload["input_hash"]:
                return _unavailable_service_assessment(payload, "snapshot_changed")
            return _unavailable_service_assessment(payload, reason)
        try:
            assessment = _validated_service_assessment(
                raw, payload, allowed_evidence_ids, risk_evidence,
            )
        except Exception:
            return _unavailable_service_assessment(payload, "invalid_response")
        with store.connection() as connection:
            current, _, _ = _service_assessment_input(_row_or_404(connection, run_key))
        if current["snapshot_version"] != payload["snapshot_version"] or current["input_hash"] != payload["input_hash"]:
            return _unavailable_service_assessment(payload, "snapshot_changed")
        return ServiceAssessmentResponse(
            **assessment.model_dump(),
            availability=availability,
            provider=provider,
            model=model,
            unavailable_reason=None,
            fallback_reason=fallback_reason,
        ).model_dump()

    @app.post("/v1/runs/{run_id}/health-capacity-assessment")
    def assess_health_capacity(run_id: uuid.UUID, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            snapshot_version = int(row["snapshot_version"])
            try:
                payload, allowed_evidence_ids, risk_evidence = _health_capacity_assessment_input(row)
            except Exception:
                return _abstain_health_capacity_assessment(snapshot_version, "INVALID_SNAPSHOT")

        if payload["input_hash"] != _health_capacity_input_hash(payload):
            return _abstain_health_capacity_assessment(
                snapshot_version, "INVALID_SNAPSHOT", str(payload["input_hash"]),
            )
        try:
            assessment = HealthCapacityAssessmentResponse.model_validate(
                _build_health_capacity_assessment(payload)
            )
        except Exception:
            return _abstain_health_capacity_assessment(
                snapshot_version, "INVALID_RESPONSE", str(payload["input_hash"]),
            )

        expected_risk_codes = set(payload["allowed_risk_codes"])
        if (
            assessment.contract_version != HEALTH_CAPACITY_ASSESSMENT_VERSION
            or assessment.snapshot_version != snapshot_version
            or assessment.input_hash != payload["input_hash"]
            or not set(assessment.evidence_ids).issubset(allowed_evidence_ids)
            or set(assessment.risk_codes) != expected_risk_codes
            or any(
                not set(assessment.evidence_ids).intersection(risk_evidence[code])
                for code in assessment.risk_codes
            )
            or any(
                not set(item.evidence_ids).issubset(allowed_evidence_ids)
                or not set(item.evidence_ids).intersection(
                    risk_evidence[HEALTH_CAPACITY_RECOMMENDATION_RISK[item.code]]
                )
                for item in assessment.recommendations
            )
        ):
            return _abstain_health_capacity_assessment(
                snapshot_version, "INVALID_RESPONSE", str(payload["input_hash"]),
            )

        with store.connection() as connection:
            try:
                current, _, _ = _health_capacity_assessment_input(
                    _row_or_404(connection, run_key)
                )
            except Exception:
                return _abstain_health_capacity_assessment(
                    snapshot_version, "INVALID_SNAPSHOT", str(payload["input_hash"]),
                )
        if (
            current["snapshot_version"] != payload["snapshot_version"]
            or current["input_hash"] != payload["input_hash"]
            or current["input_hash"] != _health_capacity_input_hash(current)
        ):
            return _abstain_health_capacity_assessment(
                snapshot_version, "SNAPSHOT_CHANGED", str(payload["input_hash"]),
            )
        return assessment.model_dump()

    def persisted_mpc_plan(run_id: uuid.UUID) -> dict[str, object] | None:
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            state = json.loads(row["state_json"])
            version = int(row["snapshot_version"])
            raw_cursor = state.get("cursor")
            if (raw_cursor is None and state["ledger"]) or (
                raw_cursor is not None and raw_cursor >= REPLAY_INTERVALS
            ):
                return None
            cursor = raw_cursor or 0
            try:
                simulation = _simulation_from_state(state, version, cursor)
                data = _mpc_input(
                    simulation, version, APPENDIX_A_MPC_PROFILE, cursor, state,
                )
                digest = input_hash(data)
            except (KeyError, TypeError, ValueError, IndexError):
                return None

            candidate_set = connection.execute(
                "SELECT * FROM candidate_sets WHERE run_id = ? AND snapshot_version = ? "
                "AND input_hash = ? AND profile_version = ? AND status = 'valid' "
                "ORDER BY created_at DESC LIMIT 1",
                (run_key, version, digest, APPENDIX_A_MPC_PROFILE.version),
            ).fetchone()
            if candidate_set is None:
                return None
            try:
                candidate_ids = json.loads(candidate_set["candidate_ids_json"])
                omissions = json.loads(candidate_set["omissions_json"])
            except (TypeError, json.JSONDecodeError):
                return None
            if (
                not isinstance(candidate_ids, list)
                or not candidate_ids
                or len(candidate_ids) > 3
                or any(not isinstance(item, str) for item in candidate_ids)
                or len(set(candidate_ids)) != len(candidate_ids)
                or not isinstance(omissions, list)
            ):
                return None

            members = connection.execute(
                "SELECT * FROM candidates WHERE run_id = ? AND candidate_set_id = ?",
                (run_key, candidate_set["candidate_set_id"]),
            ).fetchall()
            members_by_id = {str(item["candidate_id"]): item for item in members}
            if set(members_by_id) != set(candidate_ids):
                return None
            emitted_candidates = []
            candidate_hashes: dict[str, str] = {}
            for candidate_id in candidate_ids:
                member = members_by_id[candidate_id]
                if (
                    member["status"] != "valid"
                    or member["snapshot_version"] != version
                    or member["input_hash"] != digest
                    or member["profile_version"] != APPENDIX_A_MPC_PROFILE.version
                ):
                    return None
                try:
                    candidate = json.loads(member["candidate_json"])
                except (TypeError, json.JSONDecodeError):
                    return None
                if not isinstance(candidate, dict) or {"candidate_id", "candidate_hash"} & candidate.keys():
                    return None
                candidate_hash = _candidate_digest(member["candidate_json"])
                candidate_hashes[candidate_id] = candidate_hash
                emitted_candidates.append({
                    "candidate_id": candidate_id,
                    "candidate_hash": candidate_hash,
                    **candidate,
                })

            set_digest = _decision_candidate_set_hash(
                str(candidate_set["candidate_set_id"]), version, digest,
                candidate_ids, candidate_hashes,
            )
            if candidate_set["candidate_set_hash"] != set_digest:
                return None
            return {
                "contract_version": MPC_CANDIDATE_SET_VERSION,
                "candidate_set_id": candidate_set["candidate_set_id"],
                "candidate_ids": candidate_ids,
                "candidate_count": len(candidate_ids),
                "candidates": emitted_candidates,
                "candidate_hashes": candidate_hashes,
                "omissions": omissions,
                "snapshot_version": version,
                "cursor": cursor,
                "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                "input_hash": digest,
                "candidate_set_hash": set_digest,
                "profile_version": APPENDIX_A_MPC_PROFILE.version,
                "strategy": MPC_STRATEGY,
            }

    def assess_decision(run_id: uuid.UUID) -> dict[str, object]:
        plan = persisted_mpc_plan(run_id)
        if plan is None:
            try:
                planned = post_plan(run_id, PlanRequest())
            except ApiError:
                return {"unavailable_reason": "planner_unavailable"}

            if isinstance(planned, JSONResponse):
                if planned.status_code >= 400:
                    try:
                        error = json.loads(planned.body)
                    except (TypeError, json.JSONDecodeError):
                        error = {}
                    if error.get("code") == "already_committed":
                        run_key = str(run_id)
                        with store.connection() as connection:
                            row = _row_or_404(connection, run_key)
                            digest = _evaluation_round_input_hash(run_key, row)
                            return EvaluationDecisionAssessment(
                                contract_version=EVALUATION_DECISION_VERSION,
                                source=DECISION_AGENT_SOURCE,
                                snapshot_version=int(row["snapshot_version"]),
                                input_hash=digest,
                                candidate_set_hash=None,
                                candidate_ids=[],
                                selected_candidate_id=None,
                                candidate_count=0,
                                status="ABSTAIN",
                                decision="ABSTAIN",
                                recommended_action=None,
                                preview_only=True,
                                reason_codes=["PLAN_ABSENT"],
                                evidence_ids=["decision.snapshot.version"],
                            ).model_dump()
                    return {"unavailable_reason": "planner_unavailable"}
                plan = json.loads(planned.body)
            elif isinstance(planned, dict):
                plan = planned
            else:
                return {"unavailable_reason": "planner_unavailable"}

        candidate_ids = plan.get("candidate_ids", [])
        candidate_hashes = plan.get("candidate_hashes", {})
        if not isinstance(candidate_ids, list) or not isinstance(candidate_hashes, dict):
            return {"unavailable_reason": "planner_unavailable"}
        if candidate_ids:
            decision_request = DecisionRequest(
                snapshot_version=plan["snapshot_version"],
                candidate_set_id=plan["candidate_set_id"],
                candidate_ids=candidate_ids,
                candidate_hashes=candidate_hashes,
                input_hash=plan["input_hash"],
                candidate_set_hash=plan["candidate_set_hash"],
            )
        else:
            decision_request = DecisionRequest(snapshot_version=plan["snapshot_version"])

        try:
            raw_decision = decide_run(run_id, decision_request)
            if isinstance(raw_decision, JSONResponse):
                raw_decision = json.loads(raw_decision.body)
            response = DecisionAgentResponse.model_validate(raw_decision)
        except ApiError:
            return {"unavailable_reason": "planner_unavailable"}

        evidence_ids = ["decision.snapshot.version"]
        if response.candidate_id is not None:
            prefix = f"decision.candidate.{response.candidate_id}."
            suffixes = {
                "action", "physical", "plan_hash", "service",
                "first_action_service", "margin_brl", "cycling_dc_kwh", "mode_changes",
            }
            evidence_ids.extend(
                item.evidence_id for item in response.evidence
                if item.evidence_id.startswith(prefix)
                and item.evidence_id[len(prefix):] in suffixes
            )
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            digest = _evaluation_round_input_hash(run_key, row)
        return EvaluationDecisionAssessment(
            contract_version=EVALUATION_DECISION_VERSION,
            source=response.source,
            snapshot_version=response.snapshot_version,
            input_hash=digest,
            candidate_set_hash=response.candidate_set_hash,
            candidate_ids=response.candidate_ids,
            selected_candidate_id=response.candidate_id,
            candidate_count=response.candidate_count,
            status=response.status,
            decision=response.decision,
            recommended_action=response.recommended_action,
            preview_only=True,
            reason_codes=response.reason_codes,
            evidence_ids=evidence_ids,
        ).model_dump()

    def evaluate_market_role(run_id: uuid.UUID) -> dict[str, object]:
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            payload, allowed_evidence_ids, has_market_data = _market_assessment_input(row)
        if not has_market_data:
            return _unavailable_market_assessment(payload, "no_market_data")
        risk_evidence = _market_risk_evidence(payload)
        allowed_risk_codes = [code for code in MARKET_RISK_CODES if code in risk_evidence]
        try:
            completion = complete_market(
                payload,
                _market_response_schema(allowed_evidence_ids, allowed_risk_codes),
                lambda raw: _validated_market_assessment(
                    raw, payload, allowed_evidence_ids, risk_evidence,
                ),
                lambda: _deterministic_market_assessment(
                    payload, allowed_evidence_ids, risk_evidence,
                ),
            )
            raw, provider, model, availability, fallback_reason = _completion_details(completion)
            assessment = _validated_market_assessment(
                raw, payload, allowed_evidence_ids, risk_evidence,
            )
            return MarketAssessmentResponse(
                **assessment.model_dump(), availability=availability, provider=provider,
                model=model, unavailable_reason=None, fallback_reason=fallback_reason,
            ).model_dump()
        except MarketProviderError as error:
            return _unavailable_market_assessment(payload, error.reason)
        except Exception:
            return _unavailable_market_assessment(payload, "invalid_response")

    def evaluate_service_role(run_id: uuid.UUID) -> dict[str, object]:
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            payload, allowed_evidence_ids, risk_evidence = _service_assessment_input(row)
        try:
            completion = complete_service(
                payload,
                _service_response_schema(allowed_evidence_ids),
                lambda raw: _validated_service_assessment(
                    raw, payload, allowed_evidence_ids, risk_evidence,
                ),
                lambda: _deterministic_service_assessment(
                    payload, allowed_evidence_ids, risk_evidence,
                ),
            )
            raw, provider, model, availability, fallback_reason = _completion_details(completion)
            assessment = _validated_service_assessment(
                raw, payload, allowed_evidence_ids, risk_evidence,
            )
            return ServiceAssessmentResponse(
                **assessment.model_dump(), availability=availability, provider=provider,
                model=model, unavailable_reason=None, fallback_reason=fallback_reason,
            ).model_dump()
        except MarketProviderError as error:
            return _unavailable_service_assessment(payload, error.reason)
        except Exception:
            return _unavailable_service_assessment(payload, "invalid_response")

    def evaluate_health_capacity_role(run_id: uuid.UUID) -> dict[str, object]:
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            payload, allowed_evidence_ids, risk_evidence = _health_capacity_assessment_input(row)
        if payload["input_hash"] != _health_capacity_input_hash(payload):
            raise ValueError("health specialist input hash is invalid")

        validate_response = lambda raw: _validated_health_capacity_specialist(
            raw, payload, allowed_evidence_ids, risk_evidence,
        )
        completion = _routed_completion(
            provider_router,
            "health_capacity",
            payload,
            _health_capacity_specialist_response_schema(
                allowed_evidence_ids, list(payload["allowed_risk_codes"]),
            ),
            HEALTH_CAPACITY_SPECIALIST_SYSTEM_PROMPT,
            validate_response,
            lambda: _build_health_capacity_specialist_fallback(payload),
        )
        raw, provider, model, availability, fallback_reason = _completion_details(completion)
        assessment = _validated_health_capacity_specialist(
            raw, payload, allowed_evidence_ids, risk_evidence,
        )
        return HealthCapacitySpecialistAssessmentResponse(
            **assessment.model_dump(),
            availability=availability,
            provider=provider,
            model=model,
            fallback_reason=fallback_reason,
        ).model_dump()

    def evaluate_round_decision(run_id: uuid.UUID) -> dict[str, object]:
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            round_row = connection.execute(
                "SELECT round_id FROM evaluation_rounds WHERE run_id = ? "
                "AND snapshot_version = ? AND input_hash = ?",
                (run_key, int(row["snapshot_version"]), _evaluation_round_input_hash(run_key, row)),
            ).fetchone()
            specialist_rows = connection.execute(
                "SELECT brief_json FROM evaluation_briefs WHERE round_id = ? "
                "AND role IN ('market', 'service', 'health_capacity') AND status = 'completed'",
                (round_row["round_id"],),
            ).fetchall() if round_row else []
            briefs = [json.loads(item["brief_json"] or "{}") for item in specialist_rows]
            failed_model = any(
                brief.get("assessment", {}).get("availability") == "DETERMINISTIC"
                and brief.get("assessment", {}).get("fallback_reason") == "provider_unavailable"
                for brief in briefs
            )
            digest = _evaluation_round_input_hash(run_key, row)
            version = int(row["snapshot_version"])
            prior_hold_active = model_failure_hold_active(connection, row)
        if not failed_model and not prior_hold_active:
            return assess_decision(run_id)
        if not failed_model:
            return EvaluationDecisionAssessment(
                contract_version=EVALUATION_DECISION_VERSION,
                source=DECISION_AGENT_SOURCE,
                snapshot_version=version,
                input_hash=digest,
                candidate_set_hash=None,
                candidate_ids=[],
                selected_candidate_id=None,
                candidate_count=0,
                status="ABSTAIN",
                decision="ABSTAIN",
                recommended_action=None,
                preview_only=True,
                reason_codes=["PLAN_ABSENT"],
                evidence_ids=["decision.snapshot.version"],
            ).model_dump()
        plan = persisted_mpc_plan(run_id)
        candidate_ids = list(plan["candidate_ids"]) if plan else []
        return EvaluationDecisionAssessment(
            contract_version=EVALUATION_DECISION_VERSION,
            source=DECISION_AGENT_SOURCE,
            snapshot_version=version,
            input_hash=digest,
            candidate_set_hash=plan["candidate_set_hash"] if plan else None,
            candidate_ids=candidate_ids,
            selected_candidate_id=None,
            candidate_count=len(candidate_ids),
            status="ABSTAIN",
            decision="ABSTAIN",
            recommended_action=None,
            preview_only=True,
            reason_codes=["MODEL_UNAVAILABLE"],
            evidence_ids=["decision.snapshot.version"],
        ).model_dump()

    round_handlers: dict[EvaluationRole, Callable[[uuid.UUID], dict[str, object]]] = {
        "market": evaluate_market_role,
        "service": evaluate_service_role,
        "health_capacity": evaluate_health_capacity_role,
        "decision": evaluate_round_decision,
    }
    round_models = {
        "market": MarketAssessmentResponse,
        "service": ServiceAssessmentResponse,
        "health_capacity": HealthCapacitySpecialistAssessmentResponse,
        "decision": EvaluationDecisionAssessment,
    }

    def decision_role_evidence(row, assessment: EvaluationDecisionAssessment) -> set[str]:
        allowed = {"decision.snapshot.version"}
        plan = persisted_mpc_plan(uuid.UUID(str(row["run_id"])))
        if plan is None:
            if assessment.candidate_ids or assessment.candidate_set_hash is not None:
                raise ValueError("decision assessment references a candidate set that is not current")
            return allowed
        if (
            assessment.snapshot_version != plan["snapshot_version"]
            or assessment.candidate_ids != plan["candidate_ids"]
            or assessment.candidate_set_hash != plan["candidate_set_hash"]
        ):
            raise ValueError("decision assessment does not match the validated planner set")
        if assessment.selected_candidate_id is not None:
            prefix = f"decision.candidate.{assessment.selected_candidate_id}."
            allowed.update(prefix + suffix for suffix in (
                "action", "physical", "plan_hash", "service",
                "first_action_service", "margin_brl", "cycling_dc_kwh", "mode_changes",
            ))
        return allowed

    def evaluation_round_view(connection, round_row) -> dict[str, object]:
        brief_rows = connection.execute(
            "SELECT role, status, brief_json, failure_code FROM evaluation_briefs "
            "WHERE round_id = ? ORDER BY role",
            (round_row["round_id"],),
        ).fetchall()
        by_role = {str(item["role"]): item for item in brief_rows}
        role_states = []
        for role in EVALUATION_ROLES:
            item = by_role.get(role)
            if item is None:
                continue
            brief = (
                EvaluationBrief.model_validate(json.loads(item["brief_json"])).model_dump()
                if item["brief_json"] is not None else None
            )
            role_states.append({
                "role": role,
                "status": item["status"],
                "failure_code": item["failure_code"],
                "brief": brief,
            })
        pending_roles = [
            item["role"] for item in role_states
            if item["status"] != "completed"
            and not (item["role"] == "decision" and item["status"] == "pending")
        ]
        model_unavailable = any(
            state["brief"] is not None
            and state["role"] in {"market", "service", "health_capacity"}
            and state["brief"]["assessment"].get("availability") == "DETERMINISTIC"
            and state["brief"]["assessment"].get("fallback_reason") == "provider_unavailable"
            for state in role_states
        )
        if not model_unavailable and round_row["status"] == "complete":
            run_row = _row_or_404(connection, str(round_row["run_id"]))
            model_unavailable = model_failure_hold_active(connection, run_row)
        return EvaluationRoundResponse(
            contract_version="evaluation-round.v1",
            round_id=round_row["round_id"],
            run_id=round_row["run_id"],
            snapshot_version=int(round_row["snapshot_version"]),
            input_hash=round_row["input_hash"],
            status=round_row["status"],
            roles=role_states,
            pending_roles=pending_roles,
            safety_fallback=(
                {
                    "mode": "HOLD",
                    "effective_export_kw": 0.0,
                    "reason_code": "MODEL_UNAVAILABLE",
                    "message": "No model provider completed the assessment. Dispatch is held at zero export until a new evaluation succeeds.",
                } if model_unavailable else None
            ),
            created_at=round_row["created_at"],
            updated_at=round_row["updated_at"],
        ).model_dump()

    def mark_round_stale(connection, round_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "UPDATE evaluation_rounds SET status = 'stale', updated_at = ? WHERE round_id = ?",
            (now, round_id),
        )
        connection.execute(
            "UPDATE evaluation_briefs SET status = 'stale', brief_json = NULL, "
            "failure_code = 'snapshot_changed', lease_until = NULL, worker_id = NULL, "
            "updated_at = ? WHERE round_id = ? AND status IN ('pending', 'running', 'retry')",
            (now, round_id),
        )

    @app.get("/v1/runs/{run_id}/evaluation-round")
    def get_evaluation_round(run_id: uuid.UUID):
        run_key = str(run_id)
        with store.connection() as connection:
            run_row = _row_or_404(connection, run_key)
            snapshot_version = int(run_row["snapshot_version"])
            digest = _evaluation_round_input_hash(run_key, run_row)
            round_row = connection.execute(
                "SELECT * FROM evaluation_rounds WHERE run_id = ? AND snapshot_version = ? AND input_hash = ?",
                (run_key, snapshot_version, digest),
            ).fetchone()
            return {"round": evaluation_round_view(connection, round_row) if round_row else None}

    @app.post("/v1/runs/{run_id}/evaluation-round")
    def post_evaluation_round(run_id: uuid.UUID, request: Request, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        routing_limits = live_routing_limits()
        routing_deadline_at = (
            now_dt + timedelta(seconds=float(routing_limits["deadline_seconds"]))
        ).isoformat()
        with store.transaction() as connection:
            run_row = _row_or_404(connection, run_key, for_update=True)
            snapshot_version = int(run_row["snapshot_version"])
            digest = _evaluation_round_input_hash(run_key, run_row)
            round_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO evaluation_rounds "
                "(round_id, run_id, snapshot_version, input_hash, status, created_at, updated_at, routing_deadline_at) "
                "VALUES (?, ?, ?, ?, 'running', ?, ?, ?) "
                "ON CONFLICT(run_id, snapshot_version, input_hash) DO NOTHING",
                (round_id, run_key, snapshot_version, digest, now, now, routing_deadline_at),
            )
            round_row = connection.execute(
                "SELECT * FROM evaluation_rounds WHERE run_id = ? AND snapshot_version = ? AND input_hash = ?",
                (run_key, snapshot_version, digest),
            ).fetchone()
            if round_row is None:
                raise ApiError(503, "evaluation_round_unavailable", "The evaluation round could not be initialized.", True)
            for role in EVALUATION_ROLES:
                connection.execute(
                    "INSERT INTO evaluation_briefs "
                    "(round_id, role, status, role_input_hash, brief_json, failure_code, updated_at) "
                    "VALUES (?, ?, 'pending', NULL, NULL, NULL, ?) ON CONFLICT(round_id, role) DO NOTHING",
                    (round_row["round_id"], role, now),
                )
            if round_row["status"] in {"stale", "complete"}:
                return evaluation_round_view(connection, round_row)

            session_id = str(run_row["session_id"])
            round_created_at = str(round_row["created_at"])
            stored_deadline = round_row["routing_deadline_at"]
            if isinstance(stored_deadline, datetime):
                round_deadline_at = stored_deadline.astimezone(timezone.utc).isoformat()
            else:
                round_deadline_at = str(stored_deadline)

        routing_context = make_routing_context(
            str(round_row["round_id"]), session_id, snapshot_version, digest,
            round_created_at, round_deadline_at,
        )

        for role in EVALUATION_ROLES:
            invalid_snapshot = False
            with store.transaction() as connection:
                current_run = _row_or_404(connection, run_key, for_update=True)
                current_round = connection.execute(
                    "SELECT * FROM evaluation_rounds WHERE round_id = ?",
                    (round_row["round_id"],),
                ).fetchone()
                if current_round is None or current_round["status"] in {"stale", "complete"}:
                    break
                if (
                    int(current_run["snapshot_version"]) != snapshot_version
                    or _evaluation_round_input_hash(run_key, current_run) != digest
                ):
                    mark_round_stale(connection, str(round_row["round_id"]))
                    break
                if role == "decision":
                    specialist_states = connection.execute(
                        "SELECT role, status, failure_code FROM evaluation_briefs "
                        "WHERE round_id = ? AND role IN ('market', 'service', 'health_capacity') "
                        "ORDER BY CASE role WHEN 'market' THEN 0 WHEN 'service' THEN 1 ELSE 2 END",
                        (round_row["round_id"],),
                    ).fetchall()
                    unresolved = [item for item in specialist_states if item["status"] != "completed"]
                    if unresolved:
                        continue
                try:
                    role_input_hash, _ = _evaluation_role_context(current_run, role)
                except Exception:
                    role_input_hash = None
                    invalid_snapshot = True
                claim = _claim_evaluation_role(
                    connection, str(round_row["round_id"]), role, role_input_hash,
                )
                if claim is None:
                    continue
                fencing_token, worker_id = claim
                connection.execute(
                    "UPDATE evaluation_rounds SET status = 'running', updated_at = ? "
                    "WHERE round_id = ? AND status != 'stale'",
                    (datetime.now(timezone.utc).isoformat(), round_row["round_id"]),
                )

            if invalid_snapshot:
                with store.transaction() as connection:
                    current_run = _row_or_404(connection, run_key, for_update=True)
                    current_round = connection.execute(
                        "SELECT status FROM evaluation_rounds WHERE round_id = ?",
                        (round_row["round_id"],),
                    ).fetchone()
                    if (
                        current_round is not None and current_round["status"] != "stale"
                        and int(current_run["snapshot_version"]) == snapshot_version
                        and _evaluation_round_input_hash(run_key, current_run) == digest
                    ):
                        saved = _save_evaluation_role_claim(
                            connection, str(round_row["round_id"]), role,
                            fencing_token, worker_id, status="retry", brief_json=None,
                            failure_code="invalid_snapshot",
                        )
                        if saved:
                            _trace(connection, run_key, "evaluation.role.retry", snapshot_version, {
                                "round_id": str(round_row["round_id"]),
                                "role": role,
                                "failure_code": "invalid_snapshot",
                            })
                continue

            try:
                token = _ACTIVE_ROUTING_CONTEXT.set(routing_context)
                try:
                    result = _evaluate_round_role(role, run_id, round_handlers)
                finally:
                    _ACTIVE_ROUTING_CONTEXT.reset(token)
            except Exception:
                result = {}

            with store.transaction() as connection:
                current_run = _row_or_404(connection, run_key, for_update=True)
                current_round = connection.execute(
                    "SELECT * FROM evaluation_rounds WHERE round_id = ?",
                    (round_row["round_id"],),
                ).fetchone()
                if current_round is None or current_round["status"] == "stale":
                    break
                if (
                    int(current_run["snapshot_version"]) != snapshot_version
                    or _evaluation_round_input_hash(run_key, current_run) != digest
                ):
                    mark_round_stale(connection, str(round_row["round_id"]))
                    break
                try:
                    current_role_hash, allowed_evidence = _evaluation_role_context(current_run, role)
                    assessment = round_models[role].model_validate(result)
                    if role == "decision":
                        assert isinstance(assessment, EvaluationDecisionAssessment)
                        allowed_evidence = decision_role_evidence(current_run, assessment)
                    evidence_ids = set(assessment.evidence_ids)
                    if (
                        current_role_hash != role_input_hash
                        or assessment.snapshot_version != snapshot_version
                        or assessment.input_hash != role_input_hash
                        or not evidence_ids.issubset(allowed_evidence)
                    ):
                        raise ValueError("assessment does not match the current round inputs")
                except Exception:
                    failure_code = "invalid_response"
                    assessment = None
                stale_result = (
                    role == "health_capacity"
                    and isinstance(result, dict)
                    and result.get("abstain_reason") == "SNAPSHOT_CHANGED"
                ) or (
                    role in {"market", "service"}
                    and isinstance(result, dict)
                    and result.get("unavailable_reason") == "snapshot_changed"
                ) or (
                    role == "decision"
                    and isinstance(result, dict)
                    and result.get("contract_version") == EVALUATION_DECISION_VERSION
                    and (
                        type(result.get("snapshot_version")) is int
                        and result.get("snapshot_version") != snapshot_version
                        or isinstance(result.get("input_hash"), str)
                        and re.fullmatch(r"[0-9a-f]{64}", result["input_hash"]) is not None
                        and result["input_hash"] != digest
                    )
                )
                if stale_result:
                    if _save_evaluation_role_claim(
                        connection, str(round_row["round_id"]), role,
                        fencing_token, worker_id, status="stale", brief_json=None,
                        failure_code="snapshot_changed",
                    ):
                        _trace(connection, run_key, "evaluation.role.stale", snapshot_version, {
                            "round_id": str(round_row["round_id"]),
                            "role": role,
                            "failure_code": "snapshot_changed",
                        })
                        mark_round_stale(connection, str(round_row["round_id"]))
                    break

                unavailable_reason = (
                    result.get("unavailable_reason") if isinstance(result, dict) else None
                )
                abstain_reason = result.get("abstain_reason") if isinstance(result, dict) else None
                if assessment is not None and (
                    unavailable_reason is None or unavailable_reason == "no_market_data"
                ) and abstain_reason is None:
                    brief = EvaluationBrief(
                        role=role,
                        round_input_hash=digest,
                        assessment=assessment,
                        routing=routing_context.receipt_for(role, role_input_hash),
                    ).model_dump()
                    saved = _save_evaluation_role_claim(
                        connection, str(round_row["round_id"]), role,
                        fencing_token, worker_id, status="completed",
                        brief_json=_json(brief), failure_code=None,
                    )
                else:
                    failure_code = (
                        unavailable_reason if unavailable_reason in {
                            "provider_disabled", "secret_missing", "eligibility_unconfirmed",
                            "provider_unavailable", "invalid_response",
                        } else "invalid_snapshot" if abstain_reason == "INVALID_SNAPSHOT"
                        else "invalid_response" if abstain_reason == "INVALID_RESPONSE"
                        else failure_code if assessment is None else "invalid_response"
                    )
                    saved = _save_evaluation_role_claim(
                        connection, str(round_row["round_id"]), role,
                        fencing_token, worker_id, status="retry", brief_json=None,
                        failure_code=failure_code,
                    )
                    if saved:
                        _trace(connection, run_key, "evaluation.role.retry", snapshot_version, {
                            "round_id": str(round_row["round_id"]),
                            "role": role,
                            "failure_code": failure_code,
                        })

        store.release_live_round(str(round_row["round_id"]))
        with store.transaction() as connection:
            current_run = _row_or_404(connection, run_key, for_update=True)
            current_round = connection.execute(
                "SELECT * FROM evaluation_rounds WHERE round_id = ?",
                (round_row["round_id"],),
            ).fetchone()
            if current_round is None:
                return {"round": None}
            if current_round["status"] != "stale" and (
                int(current_run["snapshot_version"]) != snapshot_version
                or _evaluation_round_input_hash(run_key, current_run) != digest
            ):
                mark_round_stale(connection, str(round_row["round_id"]))
                current_round = connection.execute(
                    "SELECT * FROM evaluation_rounds WHERE round_id = ?",
                    (round_row["round_id"],),
                ).fetchone()
            if current_round["status"] != "stale":
                row_lock = " FOR UPDATE" if getattr(connection, "dialect", "sqlite") == "postgres" else ""
                checkpoints = connection.execute(
                    "SELECT status FROM evaluation_briefs WHERE round_id = ? ORDER BY role" + row_lock,
                    (round_row["round_id"],),
                ).fetchall()
                pending_count = sum(item["status"] not in {"completed", "stale"} for item in checkpoints)
                if getattr(connection, "dialect", "sqlite") == "postgres":
                    active_count = connection.execute(
                        "SELECT COUNT(*) FROM evaluation_briefs WHERE round_id = ? "
                        "AND status = 'running' AND lease_until > clock_timestamp()",
                        (round_row["round_id"],),
                    ).fetchone()[0]
                else:
                    active_count = connection.execute(
                        "SELECT COUNT(*) FROM evaluation_briefs WHERE round_id = ? "
                        "AND status = 'running' AND julianday(lease_until) > julianday('now')",
                        (round_row["round_id"],),
                    ).fetchone()[0]
                status = (
                    "complete" if pending_count == 0
                    else "running" if active_count > 0
                    else "retry"
                )
                connection.execute(
                    "UPDATE evaluation_rounds SET status = ?, updated_at = ? WHERE round_id = ?",
                    (status, datetime.now(timezone.utc).isoformat(), round_row["round_id"]),
                )
                current_round = connection.execute(
                    "SELECT * FROM evaluation_rounds WHERE round_id = ?",
                    (round_row["round_id"],),
                ).fetchone()
            current_view = evaluation_round_view(connection, current_round)
            if current_view["safety_fallback"] is not None:
                invalidated = connection.execute(
                    "UPDATE decision_quotes SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'issued'",
                    (run_key,),
                ).rowcount
                _trace(connection, run_key, "model.failure.hold", snapshot_version, {
                    "reason_code": "MODEL_UNAVAILABLE",
                    "mode": "HOLD",
                    "effective_export_kw": 0.0,
                    "invalidated_quote_count": invalidated,
                })
            elif current_round["status"] == "complete":
                latest_events = connection.execute(
                    "SELECT event_json FROM trace WHERE run_id = ? ORDER BY seq DESC",
                    (run_key,),
                ).fetchall()
                previous_safety_event = next((
                    json.loads(item["event_json"]).get("type")
                    for item in latest_events
                    if json.loads(item["event_json"]).get("type")
                    in {"model.failure.hold", "model.failure.recovered"}
                ), None)
                if previous_safety_event == "model.failure.hold":
                    _trace(connection, run_key, "model.failure.recovered", snapshot_version, {
                        "reason_code": "MODEL_UNAVAILABLE",
                        "recovered_by_round_id": str(current_round["round_id"]),
                    })
            return current_view

    def model_failure_hold_active(connection, row) -> bool:
        run_key = str(row["run_id"])
        events = connection.execute(
            "SELECT event_json FROM trace WHERE run_id = ? ORDER BY seq DESC",
            (run_key,),
        ).fetchall()
        hold_event = next((
            json.loads(item["event_json"]) for item in events
            if json.loads(item["event_json"]).get("type") == "model.failure.hold"
        ), None)
        if hold_event is None:
            return False
        version = int(row["snapshot_version"])
        digest = _evaluation_round_input_hash(run_key, row)
        current_round = connection.execute(
            "SELECT round_id, status, created_at FROM evaluation_rounds WHERE run_id = ? "
            "AND snapshot_version = ? AND input_hash = ?",
            (run_key, version, digest),
        ).fetchone()
        if (
            current_round is None or current_round["status"] != "complete"
            or str(current_round["created_at"]) <= str(hold_event["at"])
        ):
            return True
        briefs = connection.execute(
            "SELECT brief_json FROM evaluation_briefs WHERE round_id = ? "
            "AND role IN ('market', 'service', 'health_capacity') AND status = 'completed'",
            (current_round["round_id"],),
        ).fetchall()
        if len(briefs) != 3:
            return True
        return any(
            (assessment := json.loads(item["brief_json"] or "{}").get("assessment", {}))
            .get("availability") not in {"LIVE", "PROVIDER_FALLBACK"}
            for item in briefs
        )

    def reject_while_model_unavailable(connection, row) -> None:
        if model_failure_hold_active(connection, row):
            raise ApiError(
                409,
                "model_unavailable_hold",
                "The current evaluation is held at zero export because no model provider completed. Start a new run or complete a fresh evaluation before dispatch.",
            )

    @app.post("/v1/runs/{run_id}/plan", status_code=201)
    def post_plan(run_id: uuid.UUID, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            reject_while_model_unavailable(connection, row)
            state = json.loads(row["state_json"])
            cursor = state.get("cursor")
            if (cursor is None and state["ledger"]) or (cursor is not None and cursor >= REPLAY_INTERVALS):
                raise ApiError(409, "already_committed", "This replay has reached its final interval.")
            version = row["snapshot_version"]
            cursor = cursor or 0
            simulation = _simulation_from_state(state, version, cursor)
        try:
            data = _mpc_input(
                simulation, version, APPENDIX_A_MPC_PROFILE, cursor, state,
            )
            plan_set = plan_mpc_candidate_set(data)
        except PlanningError as error:
            solver_details = {
                "status": error.solver_status,
                "elapsed_ms": error.elapsed_ms,
                "time_limit_ms": error.time_limit_ms,
            }
            with store.transaction() as connection:
                current = _row_or_404(connection, run_key)
                if current["snapshot_version"] == version:
                    _trace(connection, run_key, "planner.unavailable", version, {
                        "code": error.code,
                        "solver": solver_details,
                    })
            raise ApiError(
                503, error.code,
                "The deterministic MPC planner did not produce a validated optimum.",
                True, {"solver": solver_details},
            ) from None
        except InvalidPlan:
            raise ApiError(503, "planner_unavailable", "The deterministic MPC planner could not produce a validated plan.", True) from None
        except ValueError as error:
            raise ApiError(409, "mpc_input_invalid", str(error)) from None

        candidate_set_id = str(uuid.uuid4())
        if len(plan_set.candidates) > 3:
            raise ApiError(503, "planner_unavailable", "The deterministic MPC planner returned more than three alternatives.", True)
        emitted_candidates = []
        emitted_actions = []
        duplicate_omissions = []
        seen_candidate_criteria = set()
        emitted_criteria = set()
        supported_criteria = {"SERVICE_CONSERVATIVE", "ADJUSTED_MARGIN"}
        reservation_by_id = {item.id: item for item in simulation.reservations}
        for item in plan_set.candidates:
            try:
                if item.criterion_id not in supported_criteria or item.criterion_id in seen_candidate_criteria:
                    raise InvalidPlan("candidate criteria must be known and unique within one set")
                seen_candidate_criteria.add(item.criterion_id)
                validate_plan(data, item.plan)
                if any(_same_first_action(item.plan.action, action) for action in emitted_actions):
                    duplicate_omissions.append(CandidateOmission(
                        item.criterion_id, "DUPLICATE_FIRST_ACTION",
                        "This criterion produced a first action already emitted in the same persisted set.",
                    ))
                    continue
                preview = _preview_mpc_action(simulation, item.plan.action)
                eligible_count = sum(
                    1 for reserve in item.plan.reservations
                    if (current_reservation := reservation_by_id.get(reserve.reservation_id)) is not None
                    and current_reservation.pack_id is not None
                    and (assigned_pack := simulation.packs.get(current_reservation.pack_id)) is not None
                    and assigned_pack.available and not assigned_pack.quarantined
                    and assigned_pack.family == current_reservation.family
                )
                service_metrics = {
                    "reservation_feasible_count": sum(
                        int(reservation.feasible) for reservation in item.plan.reservations
                    ),
                    "reservation_eligible_count": eligible_count,
                    "reservation_count": len(item.plan.reservations),
                    "reservation_shortfall_kwh": sum(
                        reservation.shortfall_kwh for reservation in item.plan.reservations
                    ),
                    "first_action_feasible": preview.service_feasible,
                }
                candidate_record = {
                    "contract_version": "mpc-candidate.v2",
                    "criterion_id": item.criterion_id,
                    "criterion_label": item.criterion_label,
                    "rationale": item.rationale,
                    "service": service_metrics,
                    "plan": asdict(item.plan),
                }
                emitted_candidates.append({
                    "candidate_id": str(uuid.uuid4()),
                    "candidate_hash": _candidate_digest(candidate_record),
                    **candidate_record,
                })
                emitted_actions.append(item.plan.action)
                emitted_criteria.add(item.criterion_id)
            except (PlanningError, InvalidPlan, StalePlan, InvalidPreview, ValueError) as error:
                raise ApiError(
                    503, "planner_unavailable",
                    f"The deterministic MPC candidate failed independent validation: {error}", True,
                ) from None
        if not emitted_candidates:
            raise ApiError(503, "planner_unavailable", "The deterministic MPC planner returned no validated candidate.", True)
        candidate_ids = [str(item["candidate_id"]) for item in emitted_candidates]
        candidate_hashes = {
            str(item["candidate_id"]): str(item["candidate_hash"])
            for item in emitted_candidates
        }
        input_digest = input_hash(data)
        set_digest = _decision_candidate_set_hash(
            candidate_set_id, version, input_digest, candidate_ids, candidate_hashes,
        )
        all_omissions = (*plan_set.omissions, *duplicate_omissions)
        omission_criteria = set()
        for omission in all_omissions:
            if (omission.criterion_id not in supported_criteria | {"OBSERVED_TARIFF_STRESS"}
                    or omission.criterion_id in emitted_criteria | omission_criteria
                    or omission.reason_code not in {
                        "DUPLICATE_FIRST_ACTION", "OBJECTIVE_UNAVAILABLE", "NO_STRESS_INPUTS",
                    }):
                raise ApiError(503, "planner_unavailable", "The deterministic MPC planner returned ambiguous omission metadata.", True)
            omission_criteria.add(omission.criterion_id)
        omissions = [asdict(item) for item in all_omissions]
        created_at = datetime.now(timezone.utc).isoformat()
        with store.transaction() as connection:
            current = _row_or_404(connection, run_key)
            if current["snapshot_version"] != version:
                raise ApiError(409, "version_conflict", "The snapshot changed while the plan was being calculated.")
            current_state = json.loads(current["state_json"])
            if (current_state.get("cursor") is None and current_state["ledger"]) or (
                current_state.get("cursor") is not None
                and current_state["cursor"] >= REPLAY_INTERVALS
            ):
                raise ApiError(409, "already_committed", "This replay has reached its final interval.")
            latest_cursor = current_state.get("cursor")
            if latest_cursor is None:
                latest_cursor = len(current_state["ledger"])
            if latest_cursor != cursor:
                raise ApiError(409, "version_conflict", "The replay cursor changed while the plan was being calculated.")
            try:
                latest_simulation = _simulation_from_state(current_state, version, cursor)
                latest_data = _mpc_input(
                    latest_simulation, version, APPENDIX_A_MPC_PROFILE, cursor,
                    current_state,
                )
                latest_digest = input_hash(latest_data)
            except (KeyError, TypeError, ValueError, IndexError):
                latest_digest = None
            if latest_digest != input_digest:
                raise ApiError(409, "version_conflict", "The MPC inputs changed while the plan was being calculated.")
            connection.execute(
                "INSERT INTO candidate_sets "
                "(candidate_set_id, run_id, snapshot_version, input_hash, profile_version, "
                "candidate_ids_json, candidate_set_hash, omissions_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'valid', ?)",
                (candidate_set_id, run_key, version, input_digest,
                 APPENDIX_A_MPC_PROFILE.version, _json(candidate_ids), set_digest,
                 _json(omissions), created_at),
            )
            for item in emitted_candidates:
                candidate_id = str(item["candidate_id"])
                connection.execute(
                    "INSERT INTO candidates "
                    "(candidate_id, run_id, candidate_set_id, snapshot_version, input_hash, "
                    "profile_version, candidate_json, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'valid', ?)",
                    (candidate_id, run_key, candidate_set_id, version, input_digest,
                     APPENDIX_A_MPC_PROFILE.version,
                     _json({key: value for key, value in item.items()
                            if key not in {"candidate_id", "candidate_hash"}}), created_at),
                )
            _trace(connection, run_key, "plan.set_created", version, {
                "candidate_set_id": candidate_set_id,
                "candidate_ids": candidate_ids,
                "candidate_set_hash": set_digest,
                "candidate_count": len(candidate_ids),
                "candidate_hashes": candidate_hashes,
                "omissions": omissions,
                "input_hash": input_digest,
                "profile_version": APPENDIX_A_MPC_PROFILE.version,
                "cursor": cursor,
                "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                "strategy": MPC_STRATEGY,
            })
        return JSONResponse(status_code=201, content={
            "contract_version": MPC_CANDIDATE_SET_VERSION,
            "candidate_set_id": candidate_set_id,
            "candidate_ids": candidate_ids,
            "candidate_count": len(candidate_ids),
            "candidates": emitted_candidates,
            "candidate_hashes": candidate_hashes,
            "omissions": omissions,
            "snapshot_version": version,
            "cursor": cursor,
            "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
            "input_hash": input_digest,
            "candidate_set_hash": set_digest,
            "profile_version": APPENDIX_A_MPC_PROFILE.version,
            "strategy": MPC_STRATEGY,
        })

    @app.post("/v1/runs/{run_id}/decision")
    def decide_run(run_id: uuid.UUID, body: DecisionRequest):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            reject_while_model_unavailable(connection, row)
            state = json.loads(row["state_json"])
            current_version = int(row["snapshot_version"])
            cursor = state.get("cursor")
            if cursor is None:
                cursor = len(state.get("ledger", []))

            current_digest: str | None = None
            simulation: Simulation | None = None
            data: MPCInput | None = None
            try:
                simulation = _simulation_from_state(state, current_version, cursor)
                data = _mpc_input(
                    simulation, current_version, APPENDIX_A_MPC_PROFILE, cursor,
                    state,
                )
                current_digest = input_hash(data)
            except (KeyError, TypeError, ValueError, IndexError):
                if body.candidate_ids:
                    return _decision_abstain(
                        current_version, "INVALID_PLAN", "CANDIDATE_INVALID",
                        evidence=[{
                            "evidence_id": "decision.snapshot.version",
                            "value": current_version,
                        }],
                        candidate_count=len(body.candidate_ids),
                    )

            snapshot_evidence = [{
                "evidence_id": "decision.snapshot.version",
                "value": current_version,
            }]
            if body.snapshot_version != current_version:
                return _decision_abstain(
                    current_version, "STALE_PLAN", "STALE_SNAPSHOT",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )
            if not body.candidate_ids:
                return _decision_abstain(
                    current_version, "PLAN_REQUIRED", "PLAN_ABSENT",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )
            if (data is None or simulation is None or current_digest is None
                    or body.input_hash != current_digest or body.candidate_set_id is None):
                return _decision_abstain(
                    current_version, "STALE_PLAN", "STALE_SNAPSHOT",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )

            candidate_set_row = connection.execute(
                "SELECT * FROM candidate_sets WHERE candidate_set_id = ? AND run_id = ?",
                (body.candidate_set_id, run_key),
            ).fetchone()
            if candidate_set_row is None:
                return _decision_abstain(
                    current_version, "CANDIDATE_NOT_EMITTED", "CANDIDATE_NOT_EMITTED",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )
            try:
                emitted_ids = json.loads(candidate_set_row["candidate_ids_json"])
            except (TypeError, json.JSONDecodeError):
                emitted_ids = None
            if (not isinstance(emitted_ids, list) or not emitted_ids
                    or len(emitted_ids) > 3
                    or any(not isinstance(item, str) for item in emitted_ids)
                    or len(set(emitted_ids)) != len(emitted_ids)
                    or set(emitted_ids) != set(body.candidate_ids)
                    or candidate_set_row["status"] != "valid"
                    or candidate_set_row["snapshot_version"] != current_version
                    or candidate_set_row["input_hash"] != current_digest
                    or candidate_set_row["profile_version"] != APPENDIX_A_MPC_PROFILE.version):
                return _decision_abstain(
                    current_version, "INVALID_CANDIDATE_SET", "CANDIDATE_SET_INVALID",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )

            expected_set_hash = _decision_candidate_set_hash(
                body.candidate_set_id, body.snapshot_version, body.input_hash,
                emitted_ids, body.candidate_hashes,
            )
            if (body.candidate_set_hash != expected_set_hash
                    or candidate_set_row["candidate_set_hash"] != expected_set_hash):
                return _decision_abstain(
                    current_version, "INVALID_CANDIDATE_SET", "CANDIDATE_SET_INVALID",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )

            candidate_rows = []
            for candidate_id in emitted_ids:
                candidate_row = connection.execute(
                    "SELECT * FROM candidates WHERE candidate_id = ? AND run_id = ? "
                    "AND candidate_set_id = ?",
                    (candidate_id, run_key, body.candidate_set_id),
                ).fetchone()
                if candidate_row is None:
                    return _decision_abstain(
                        current_version, "CANDIDATE_NOT_EMITTED", "CANDIDATE_NOT_EMITTED",
                        input_digest=current_digest, evidence=snapshot_evidence,
                    )
                if (candidate_row["snapshot_version"] != current_version
                        or candidate_row["input_hash"] != current_digest
                        or candidate_row["profile_version"] != APPENDIX_A_MPC_PROFILE.version
                        or candidate_row["status"] != "valid"):
                    return _decision_abstain(
                        current_version, "STALE_PLAN", "STALE_SNAPSHOT",
                        input_digest=current_digest, evidence=snapshot_evidence,
                    )
                candidate_digest = hashlib.sha256(
                    candidate_row["candidate_json"].encode("utf-8")
                ).hexdigest()
                if body.candidate_hashes.get(candidate_id) != candidate_digest:
                    return _decision_abstain(
                        current_version, "INVALID_PLAN", "CANDIDATE_INVALID",
                        input_digest=current_digest, evidence=snapshot_evidence,
                    )
                candidate_rows.append(candidate_row)

            scored_candidates: list[dict[str, object]] = []
            pack_by_id = {pack.id: pack for pack in data.packs}
            reservation_by_id = {
                item.id: item for item in simulation.reservations
            }
            try:
                for candidate_row in candidate_rows:
                    plan = _candidate_from_json(json.loads(candidate_row["candidate_json"]))
                    validate_plan(data, plan)
                    preview = _preview_mpc_action(simulation, plan.action)
                    reservations = sorted(
                        plan.reservations,
                        key=lambda item: (item.due_step, item.reservation_id),
                    )
                    reservation_eligibility: dict[str, bool] = {}
                    for item in reservations:
                        current_reservation = reservation_by_id.get(item.reservation_id)
                        assigned_pack = (
                            simulation.packs.get(current_reservation.pack_id)
                            if current_reservation is not None
                            and current_reservation.pack_id is not None else None
                        )
                        reservation_eligibility[item.reservation_id] = bool(
                            current_reservation is not None and assigned_pack is not None
                            and assigned_pack.available and not assigned_pack.quarantined
                            and assigned_pack.family == current_reservation.family
                        )
                    service_by_reservation = {
                        item.reservation_id: (
                            reservation_eligibility[item.reservation_id] and item.feasible
                        )
                        for item in reservations
                    }
                    service_profile = tuple(
                        (int(service_by_reservation[item.reservation_id]),
                         -round(item.shortfall_kwh, 9))
                        for item in reservations
                    ) + ((int(preview.service_feasible), 0.0),)
                    cycling_kwh = sum(
                        item.charge_kw * simulation.step_hours * pack_by_id[item.pack_id].eta_charge
                        + item.discharge_kw * simulation.step_hours
                        / pack_by_id[item.pack_id].eta_discharge
                        for item in plan.action.packs
                    )
                    scored_candidates.append({
                        "candidate_id": candidate_row["candidate_id"],
                        "candidate_hash": hashlib.sha256(
                            candidate_row["candidate_json"].encode("utf-8")
                        ).hexdigest(),
                        "plan": plan,
                        "action": _decision_action(plan),
                        "service_profile": service_profile,
                        "service_feasible": (
                            all(service_by_reservation.values())
                            and preview.service_feasible
                        ),
                        "preview_service_feasible": preview.service_feasible,
                        "margin": plan.action_economics.net_margin_brl,
                        "cycling_kwh": cycling_kwh,
                        "mode_changes": _decision_mode_changes(state, plan),
                        "reservations": reservations,
                        "reservation_eligibility": reservation_eligibility,
                    })
            except (InvalidPlan, StalePlan, InvalidPreview, ValueError,
                    TypeError, KeyError, json.JSONDecodeError):
                return _decision_abstain(
                    current_version, "INVALID_PLAN", "CANDIDATE_INVALID",
                    input_digest=current_digest, evidence=snapshot_evidence,
                )

            evidence_by_id: dict[str, dict[str, object]] = {
                "decision.snapshot.version": snapshot_evidence[0],
            }
            allowed_evidence_ids = {"decision.snapshot.version"}
            for item in scored_candidates:
                candidate_id = str(item["candidate_id"])
                plan = item["plan"]
                assert isinstance(plan, MPCPlan)
                facts: list[tuple[str, object]] = [
                    ("action", item["action"]),
                    ("physical", True),
                    ("plan_hash", item["candidate_hash"]),
                    ("service", item["service_feasible"]),
                    ("first_action_service", item["preview_service_feasible"]),
                    ("margin_brl", item["margin"]),
                    ("cycling_dc_kwh", item["cycling_kwh"]),
                    ("mode_changes", item["mode_changes"]),
                ]
                for suffix, value in facts:
                    evidence_id = f"decision.candidate.{candidate_id}.{suffix}"
                    allowed_evidence_ids.add(evidence_id)
                    evidence_by_id[evidence_id] = {
                        "evidence_id": evidence_id,
                        "value": value,
                    }
                for reservation in item["reservations"]:
                    reservation_id = reservation.reservation_id
                    for suffix, value in (
                        ("reachable_by_deadline", reservation.feasible),
                        ("assigned_pack_eligible", item["reservation_eligibility"][reservation_id]),
                        ("shortfall_kwh", reservation.shortfall_kwh),
                    ):
                        evidence_id = (
                            f"decision.candidate.{candidate_id}.reservation."
                            f"{reservation_id}.{suffix}"
                        )
                        allowed_evidence_ids.add(evidence_id)
                        evidence_by_id[evidence_id] = {
                            "evidence_id": evidence_id,
                            "value": value,
                        }

            evidence = list(evidence_by_id.values())
            if not any(bool(item["service_feasible"]) for item in scored_candidates):
                response = DecisionAgentResponse(
                    contract_version=DECISION_AGENT_VERSION,
                    source=DECISION_AGENT_SOURCE,
                    snapshot_version=current_version,
                    input_hash=current_digest,
                    candidate_set_id=body.candidate_set_id,
                    candidate_ids=emitted_ids,
                    candidate_set_hash=expected_set_hash,
                    candidate_hash=None,
                    decision_id=None,
                    candidate_id=None,
                    candidate_count=len(emitted_ids),
                    status="ABSTAIN",
                    decision="ABSTAIN",
                    recommended_action=None,
                    preview_only=True,
                    reason_codes=["ALL_CANDIDATES_INFEASIBLE"],
                    evidence=[DecisionEvidence.model_validate(item) for item in evidence],
                    fallback_code="ALL_CANDIDATES_INFEASIBLE",
                )
            else:
                selected = _select_decision_candidate(scored_candidates)
                reasons: list[DecisionReasonCode] = [
                    "PHYSICAL_VALIDATED", "SERVICE_PRIORITY", "ADJUSTED_MARGIN",
                ]
                if len(scored_candidates) == 1:
                    reasons.append("SINGLE_CANDIDATE")
                else:
                    equal_service_and_margin = [
                        item for item in scored_candidates
                        if (item["service_profile"], round(float(item["margin"]), 12))
                        == (selected["service_profile"], round(float(selected["margin"]), 12))
                    ]
                    if len(equal_service_and_margin) > 1:
                        if any(
                            round(float(item["cycling_kwh"]), 12)
                            != round(float(selected["cycling_kwh"]), 12)
                            for item in equal_service_and_margin
                        ):
                            reasons.append("LOWER_CYCLING_TIEBREAK")
                        elif any(
                            item["mode_changes"] != selected["mode_changes"]
                            for item in equal_service_and_margin
                        ):
                            reasons.append("FEWER_MODE_CHANGES_TIEBREAK")
                reasons.append("QUOTE_ONLY")
                response = DecisionAgentResponse(
                    contract_version=DECISION_AGENT_VERSION,
                    source=DECISION_AGENT_SOURCE,
                    snapshot_version=current_version,
                    input_hash=current_digest,
                    candidate_set_id=body.candidate_set_id,
                    candidate_ids=emitted_ids,
                    candidate_set_hash=expected_set_hash,
                    candidate_hash=str(selected["candidate_hash"]),
                    decision_id=str(uuid.uuid4()),
                    candidate_id=str(selected["candidate_id"]),
                    candidate_count=len(emitted_ids),
                    status="DEGRADED" if float(selected["margin"]) < -1e-9 else "OK",
                    decision="QUOTE",
                    recommended_action=selected["action"],
                    preview_only=True,
                    reason_codes=reasons,
                    evidence=[DecisionEvidence.model_validate(item) for item in evidence],
                    fallback_code="NONE",
                )

            if not {item.evidence_id for item in response.evidence}.issubset(allowed_evidence_ids):
                return _decision_abstain(
                    current_version, "INVALID_PLAN", "CANDIDATE_INVALID",
                    input_digest=current_digest, evidence=snapshot_evidence,
                    candidate_count=len(body.candidate_ids),
                )

        with store.transaction() as connection:
            latest_row = _row_or_404(connection, run_key)
            latest_version = int(latest_row["snapshot_version"])
            latest_state = json.loads(latest_row["state_json"])
            latest_cursor = latest_state.get("cursor")
            if latest_cursor is None:
                latest_cursor = len(latest_state.get("ledger", []))
            try:
                latest_simulation = _simulation_from_state(
                    latest_state, latest_version, latest_cursor,
                )
                latest_data = _mpc_input(
                    latest_simulation, latest_version, APPENDIX_A_MPC_PROFILE,
                    latest_cursor, latest_state,
                )
                latest_digest = input_hash(latest_data)
            except (KeyError, TypeError, ValueError, IndexError):
                latest_digest = None
            if (latest_version != current_version or latest_cursor != cursor
                    or latest_digest != current_digest):
                response = DecisionAgentResponse.model_validate(_decision_abstain(
                    latest_version, "STALE_PLAN", "STALE_SNAPSHOT",
                    input_digest=latest_digest,
                    evidence=[{
                        "evidence_id": "decision.snapshot.version",
                        "value": latest_version,
                    }],
                ))
            elif response.status != "ABSTAIN":
                latest_set = connection.execute(
                    "SELECT * FROM candidate_sets WHERE candidate_set_id = ? AND run_id = ?",
                    (body.candidate_set_id, run_key),
                ).fetchone()
                try:
                    latest_emitted_ids = (
                        json.loads(latest_set["candidate_ids_json"])
                        if latest_set is not None else None
                    )
                except (TypeError, json.JSONDecodeError):
                    latest_emitted_ids = None
                set_is_current = bool(
                    latest_set is not None
                    and latest_set["status"] == "valid"
                    and latest_set["snapshot_version"] == latest_version
                    and latest_set["input_hash"] == latest_digest
                    and latest_set["profile_version"] == APPENDIX_A_MPC_PROFILE.version
                    and latest_emitted_ids == response.candidate_ids
                    and latest_set["candidate_set_hash"] == response.candidate_set_hash
                    and response.candidate_set_hash == _decision_candidate_set_hash(
                        response.candidate_set_id, latest_version, latest_digest or "",
                        response.candidate_ids, body.candidate_hashes,
                    )
                )
                all_candidates_current = set_is_current
                if set_is_current:
                    for candidate_id in response.candidate_ids:
                        latest_member = connection.execute(
                            "SELECT status, snapshot_version, input_hash, profile_version, candidate_json "
                            "FROM candidates WHERE candidate_id = ? AND run_id = ? AND candidate_set_id = ?",
                            (candidate_id, run_key, response.candidate_set_id),
                        ).fetchone()
                        latest_member_hash = (
                            hashlib.sha256(latest_member["candidate_json"].encode("utf-8")).hexdigest()
                            if latest_member is not None else None
                        )
                        if (
                            latest_member is None or latest_member["status"] != "valid"
                            or latest_member["snapshot_version"] != latest_version
                            or latest_member["input_hash"] != latest_digest
                            or latest_member["profile_version"] != APPENDIX_A_MPC_PROFILE.version
                            or latest_member_hash != body.candidate_hashes.get(candidate_id)
                        ):
                            all_candidates_current = False
                            break
                candidate_row = connection.execute(
                    "SELECT status, snapshot_version, input_hash, profile_version, candidate_set_id, candidate_json "
                    "FROM candidates WHERE candidate_id = ? AND run_id = ?",
                    (response.candidate_id, run_key),
                ).fetchone()
                latest_candidate_hash = (
                    hashlib.sha256(candidate_row["candidate_json"].encode("utf-8")).hexdigest()
                    if candidate_row is not None else None
                )
                if (not all_candidates_current or candidate_row is None
                        or candidate_row["status"] != "valid"
                        or candidate_row["snapshot_version"] != latest_version
                        or candidate_row["input_hash"] != latest_digest
                        or candidate_row["profile_version"] != APPENDIX_A_MPC_PROFILE.version
                        or candidate_row["candidate_set_id"] != response.candidate_set_id
                        or latest_candidate_hash != response.candidate_hash):
                    response = DecisionAgentResponse.model_validate(_decision_abstain(
                        latest_version, "INVALID_PLAN", "CANDIDATE_INVALID",
                        input_digest=latest_digest,
                        evidence=[{
                            "evidence_id": "decision.snapshot.version",
                            "value": latest_version,
                        }],
                    ))
                else:
                    existing_quote = connection.execute(
                        "SELECT status, response_json FROM decision_quotes "
                        "WHERE run_id = ? AND snapshot_version = ? AND cursor = ? "
                        "AND candidate_set_hash = ?",
                        (run_key, current_version, cursor, expected_set_hash),
                    ).fetchone()
                    if existing_quote is not None:
                        if existing_quote["status"] == "issued":
                            response = DecisionAgentResponse.model_validate(
                                json.loads(existing_quote["response_json"])
                            )
                        else:
                            response = DecisionAgentResponse.model_validate(_decision_abstain(
                                latest_version, "STALE_PLAN", "STALE_SNAPSHOT",
                                input_digest=latest_digest,
                                evidence=[{
                                    "evidence_id": "decision.snapshot.version",
                                    "value": latest_version,
                                }],
                            ))
                    else:
                        response_data = response.model_dump()
                        connection.execute(
                            "INSERT INTO decision_quotes "
                            "(decision_id, run_id, snapshot_version, cursor, input_hash, candidate_set_id, "
                            "candidate_set_hash, candidate_hash, candidate_id, status, response_json, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?)",
                            (response.decision_id, run_key, current_version, cursor,
                             current_digest, response.candidate_set_id, expected_set_hash,
                             response.candidate_hash, response.candidate_id,
                             _json(response_data), datetime.now(timezone.utc).isoformat()),
                        )
        return response.model_dump()

    def process_command(command_id: str) -> None:
        claim = store.claim_command(command_id)
        if claim is None:
            return
        token = int(claim["fencing_token"])
        try:
            request_data = json.loads(claim["request_json"])
            if claim["operation"] == "step":
                body = StepRequest.model_validate(request_data)
                apply_step_command(
                    uuid.UUID(claim["run_id"]), body, command_id, token,
                    claim["request_hash"],
                )
            elif claim["operation"] == "event":
                event_types = {
                    "reservation.created": ReservationEvent,
                    "pack.availability_changed": PackAvailabilityEvent,
                    "swap.fulfilled": SwapFulfilledEvent,
                    "forecast.corrected": ForecastCorrectedEvent,
                    "reservation.withdrawn": ReservationWithdrawnEvent,
                    "site.export_limit_reduced": SiteExportLimitReducedEvent,
                    "telemetry.expired": TelemetryExpiredEvent,
                }
                event_type = request_data.get("type") if isinstance(request_data, dict) else None
                event_model = event_types.get(event_type)
                if event_model is None:
                    raise ApiError(422, "invalid_request", "The persisted command type is invalid.")
                body = event_model.model_validate(request_data)
                apply_event_command(
                    uuid.UUID(claim["run_id"]), body, command_id, token,
                    claim["request_hash"],
                )
            else:
                raise ApiError(422, "invalid_request", "The persisted command operation is invalid.")
        except CommandLeaseLost:
            return
        except ApiError as error:
            if error.retryable:
                store.mark_command_retry(command_id, token, error.message)
            else:
                store.mark_command_rejected(command_id, token, error)
        except Exception:
            store.mark_command_retry(command_id, token)

    app.state.command_worker = process_command
    app.state.command_store = store

    def schedule_command(background_tasks: BackgroundTasks, row: sqlite3.Row) -> None:
        if _command_needs_worker(row):
            background_tasks.add_task(app.state.command_worker, row["command_id"])

    @app.get("/v1/runs/{run_id}/commands/{command_id}")
    def get_command(run_id: uuid.UUID, command_id: uuid.UUID, background_tasks: BackgroundTasks):
        row = store.command_for_run(str(run_id), str(command_id))
        if row is None:
            raise ApiError(404, "command_not_found", "Command not found.")
        schedule_command(background_tasks, row)
        return _command_public(row)

    @app.post("/v1/runs/{run_id}/events")
    def post_event(run_id: uuid.UUID, body: EventRequest, background_tasks: BackgroundTasks):
        request_data = body.model_dump(mode="json")
        row, _ = store.enqueue_command(
            str(run_id), "event", body.idempotency_key, body.expected_version, request_data,
        )
        schedule_command(background_tasks, row)
        status = 200 if row["status"] in {"applied", "rejected"} else 202
        return JSONResponse(status_code=status, content=_command_public(row))

    def apply_event_command(run_id: uuid.UUID, body: EventRequest,
                            command_id: str, fencing_token: int,
                            request_hash: str) -> JSONResponse:
        run_key = str(run_id)
        request_data = body.model_dump(mode="json")
        response: dict[str, object]
        status: int
        with store.transaction() as connection:
            _assert_command_lease(connection, command_id, fencing_token)
            cached = _cached_command(connection, run_key, "event", body.idempotency_key, request_hash)
            if cached:
                status, response = cached
            else:
                row = _row_or_404(connection, run_key, for_update=True)
                state = json.loads(row["state_json"])
                current = row["snapshot_version"]
                if body.expected_version != current:
                    raise ApiError(409, "version_conflict", f"Expected version {body.expected_version}; current version is {current}.")
                cursor = state.get("cursor")
                if (cursor is None and state["ledger"]) or (
                    cursor is not None and cursor >= REPLAY_INTERVALS
                ):
                    raise ApiError(409, "already_committed", "This replay has reached its final interval.")
                cursor = cursor or 0
                if state["event_count"] >= MAX_EVENTS:
                    raise ApiError(429, "event_limit_reached", "A run accepts at most 96 events.")
                simulation = _simulation_from_state(state, current, cursor)
                swap_entry: SwapLedgerEntry | None = None
                try:
                    if isinstance(body, ReservationEvent):
                        simulation.add_reservation(Reservation(
                            body.reservation_id, body.family, body.due_at,
                            float(body.min_energy_kwh), body.pack_id,
                        ))
                    elif isinstance(body, ReservationWithdrawnEvent):
                        reservation = next(
                            (item for item in simulation.reservations
                             if item.id == body.reservation_id), None
                        )
                        if reservation is None:
                            raise ValueError("reservation is not active")
                        if cursor >= _deadline_cursor(
                            reservation.due_at, APPENDIX_A_MPC_PROFILE,
                        ):
                            raise ValueError(
                                "only a future reservation may be withdrawn before its due interval"
                            )
                        simulation.withdraw_reservation(body.reservation_id)
                    elif isinstance(body, ForecastCorrectedEvent):
                        overrides = state.setdefault("tariff_overrides", {})
                        if not isinstance(overrides, dict):
                            raise ValueError("tariff overrides are invalid")
                        for index, (buy, sell) in enumerate(zip(
                            body.buy_prices_brl_per_kwh,
                            body.sell_prices_brl_per_kwh,
                            strict=True,
                        )):
                            interval = cursor + body.start_offset + index
                            overrides[str(interval)] = {
                                "buy_price_brl_per_kwh": float(buy),
                                "sell_price_brl_per_kwh": float(sell),
                            }
                        (simulation.buy_price_brl_per_kwh,
                         simulation.sell_price_brl_per_kwh) = _tariff_at(
                            APPENDIX_A_MPC_PROFILE, state, cursor,
                        )
                    elif isinstance(body, SiteExportLimitReducedEvent):
                        simulation.reduce_site_export_limit(float(body.site_export_kw))
                    elif isinstance(body, TelemetryExpiredEvent):
                        simulation.expire_telemetry()
                    elif isinstance(body, SwapFulfilledEvent):
                        reservation = next(
                            (item for item in simulation.reservations
                             if item.id == body.reservation_id), None
                        )
                        if reservation is None:
                            raise ValueError("reservation is not active")
                        if cursor > _deadline_cursor(reservation.due_at, APPENDIX_A_MPC_PROFILE):
                            raise ValueError("reservation deadline has passed")
                        swap_entry = simulation.fulfill_swap(
                            body.reservation_id, body.delivered_pack_id,
                            body.returned_pack_id, float(body.returned_energy_kwh),
                        )
                        swap_entry = replace(
                            swap_entry,
                            cursor=cursor,
                            virtual_time=_virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                        )
                        simulation.swap_ledger[-1] = swap_entry
                    elif isinstance(body, PackAvailabilityEvent):
                        simulation.set_pack_available(body.pack_id, body.available)
                    else:
                        raise ValueError("unsupported event type")
                except ValueError as error:
                    raise ApiError(422, "invalid_event", str(error)) from None
                state.update(_state_from_simulation(simulation, state["ledger"]))
                if swap_entry is not None:
                    swap_record = asdict(swap_entry)
                state["cursor"] = cursor
                state["tariff_profile_version"] = APPENDIX_A_MPC_PROFILE.version
                state["event_count"] += 1
                connection.execute(
                    "UPDATE candidates SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid'", (run_key,)
                )
                connection.execute(
                    "UPDATE candidate_sets SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid'", (run_key,)
                )
                connection.execute(
                    "UPDATE decision_quotes SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'issued'", (run_key,)
                )
                version = current + 1
                response = {
                    "run_id": run_key,
                    "accepted": True,
                    "snapshot_version": version,
                    "event_type": body.type,
                    "cursor": cursor,
                    "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                }
                status = 200
                connection.execute(
                    "UPDATE runs SET snapshot_version = ?, state_json = ? WHERE run_id = ?",
                    (version, _json(state), run_key),
                )
                payload = {
                    key: value for key, value in request_data.items()
                    if key not in {"type", "expected_version", "idempotency_key"}
                }
                trace_details: dict[str, object] = {
                    "event_type": body.type,
                    "payload": payload,
                    "cursor": cursor,
                    "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                    "tariff_profile_version": APPENDIX_A_MPC_PROFILE.version,
                }
                if isinstance(body, ForecastCorrectedEvent):
                    trace_details["absolute_start_interval"] = cursor + body.start_offset
                    trace_details["corrected_interval_count"] = len(
                        body.buy_prices_brl_per_kwh
                    )
                if isinstance(body, TelemetryExpiredEvent):
                    trace_details["synthetic_scenario_event"] = True
                    trace_details["fallback_mode"] = "EXPORT_ZERO"
                    trace_details["fallback_reason"] = "telemetry_expired"
                    trace_details["effective_site_export_kw"] = 0.0
                if swap_entry is not None:
                    payload.update({
                        "family": swap_entry.family,
                        "delivered_energy_kwh": swap_entry.delivered_energy_kwh,
                        "completed_on_time": True,
                    })
                    trace_details["swap_ledger_entry"] = swap_record
                _trace(connection, run_key, body.type, version, trace_details)
                _complete_command(connection, command_id, fencing_token, status, response)
        return JSONResponse(status_code=status, content=response)

    @app.post("/v1/runs/{run_id}/step")
    def post_step(run_id: uuid.UUID, body: StepRequest, background_tasks: BackgroundTasks):
        with store.connection() as connection:
            row = _row_or_404(connection, str(run_id))
            reject_while_model_unavailable(connection, row)
        request_data = body.model_dump(mode="json")
        row, _ = store.enqueue_command(
            str(run_id), "step", body.idempotency_key, body.expected_version, request_data,
        )
        schedule_command(background_tasks, row)
        status = 200 if row["status"] in {"applied", "rejected"} else 202
        return JSONResponse(status_code=status, content=_command_public(row))

    def apply_step_command(run_id: uuid.UUID, body: StepRequest,
                           command_id: str, fencing_token: int,
                           request_hash: str) -> JSONResponse:
        run_key = str(run_id)
        request_data = body.model_dump(mode="json")
        response: dict[str, object]
        status: int
        with store.transaction() as connection:
            _assert_command_lease(connection, command_id, fencing_token)
            cached = _cached_command(connection, run_key, "step", body.idempotency_key, request_hash)
            if cached:
                status, response = cached
            else:
                row = _row_or_404(connection, run_key, for_update=True)
                reject_while_model_unavailable(connection, row)
                state = json.loads(row["state_json"])
                current = row["snapshot_version"]
                if body.expected_version != current:
                    raise ApiError(409, "version_conflict", f"Expected version {body.expected_version}; current version is {current}.")
                cursor = state.get("cursor")
                if (cursor is None and state["ledger"]) or (
                    cursor is not None and cursor >= REPLAY_INTERVALS
                ):
                    raise ApiError(409, "already_committed", "This replay has reached its final interval.")
                cursor = cursor or 0
                if body.candidate_id is not None and body.decision_id is None:
                    raise ApiError(
                        409, "decision_required",
                        "An MPC candidate cannot be committed without its server-issued decision ID.",
                    )
                simulation = _simulation_from_state(state, current, cursor)
                candidate = None
                decision_quote = None
                strategy = BASELINE_STRATEGY
                selected_candidate_id = body.candidate_id
                if body.decision_id is not None:
                    decision_quote = connection.execute(
                        "SELECT * FROM decision_quotes WHERE decision_id = ? AND run_id = ?",
                        (body.decision_id, run_key),
                    ).fetchone()
                    if decision_quote is None:
                        raise ApiError(409, "decision_not_found", "The decision ID was not issued for this run.")
                    if decision_quote["status"] != "issued":
                        code = "stale_decision" if decision_quote["status"] == "invalidated" else "decision_already_used"
                        raise ApiError(409, code, "The decision ID is no longer available for a step.")
                    if (decision_quote["snapshot_version"] != current
                            or decision_quote["cursor"] != cursor):
                        raise ApiError(409, "stale_decision", "The decision ID belongs to a different snapshot or step.")
                    if body.candidate_id != decision_quote["candidate_id"]:
                        raise ApiError(409, "decision_candidate_mismatch", "The decision ID does not authorize this candidate.")
                    selected_candidate_id = body.candidate_id
                    quoted_set_id = decision_quote["candidate_set_id"]
                    if not quoted_set_id:
                        raise ApiError(409, "stale_decision", "The decision ID has no persisted candidate set.")

                if selected_candidate_id is None:
                    entry = simulation.commit(simulation.preview())
                else:
                    candidate = connection.execute(
                        "SELECT * FROM candidates WHERE candidate_id = ? AND run_id = ? "
                        "AND candidate_set_id = ?",
                        (selected_candidate_id, run_key, quoted_set_id),
                    ).fetchone()
                    if (candidate is None or candidate["status"] != "valid"
                            or candidate["snapshot_version"] != current
                            or candidate["profile_version"] != APPENDIX_A_MPC_PROFILE.version):
                        raise ApiError(409, "stale_candidate", "The MPC candidate is missing or no longer matches this snapshot.")
                    try:
                        data = _mpc_input(
                            simulation, current, APPENDIX_A_MPC_PROFILE, cursor, state,
                        )
                        plan = _candidate_from_json(json.loads(candidate["candidate_json"]))
                        current_digest = input_hash(data)
                        if candidate["input_hash"] != current_digest:
                            raise StalePlan("candidate input hash differs from the current snapshot")
                        if decision_quote is None:
                            raise StalePlan("MPC candidate is missing its decision quote")
                        quoted_response = DecisionAgentResponse.model_validate(
                            json.loads(decision_quote["response_json"])
                        )
                        candidate_set = connection.execute(
                            "SELECT * FROM candidate_sets WHERE candidate_set_id = ? AND run_id = ?",
                            (quoted_set_id, run_key),
                        ).fetchone()
                        set_ids = (
                            json.loads(candidate_set["candidate_ids_json"])
                            if candidate_set is not None else None
                        )
                        set_candidate_hashes: dict[str, str] = {}
                        set_members_current = isinstance(set_ids, list) and bool(set_ids)
                        if set_members_current:
                            for set_candidate_id in set_ids:
                                member = connection.execute(
                                    "SELECT status, snapshot_version, input_hash, profile_version, candidate_json "
                                    "FROM candidates WHERE candidate_id = ? AND run_id = ? "
                                    "AND candidate_set_id = ?",
                                    (set_candidate_id, run_key, quoted_set_id),
                                ).fetchone()
                                if (member is None or member["status"] != "valid"
                                        or member["snapshot_version"] != current
                                        or member["input_hash"] != current_digest
                                        or member["profile_version"] != APPENDIX_A_MPC_PROFILE.version):
                                    set_members_current = False
                                    break
                                set_candidate_hashes[str(set_candidate_id)] = _candidate_digest(
                                    member["candidate_json"]
                                )
                        candidate_digest = hashlib.sha256(
                            candidate["candidate_json"].encode("utf-8")
                        ).hexdigest()
                        if (quoted_response.decision_id != body.decision_id
                                or quoted_response.status == "ABSTAIN"
                                or quoted_response.candidate_id != selected_candidate_id
                                or quoted_response.snapshot_version != current
                                or quoted_response.input_hash != current_digest
                                or quoted_response.recommended_action != _decision_action(plan)
                                or quoted_response.candidate_set_id != quoted_set_id
                                or quoted_response.candidate_ids != set_ids
                                or quoted_response.candidate_hash != decision_quote["candidate_hash"]
                                or candidate_digest != decision_quote["candidate_hash"]
                                or candidate_set is None
                                or candidate_set["status"] != "valid"
                                or candidate_set["snapshot_version"] != current
                                or candidate_set["input_hash"] != current_digest
                                or candidate_set["profile_version"] != APPENDIX_A_MPC_PROFILE.version
                                or not set_members_current
                                or quoted_response.candidate_set_hash != decision_quote["candidate_set_hash"]
                                or candidate_set["candidate_set_hash"] != decision_quote["candidate_set_hash"]
                                or decision_quote["input_hash"] != current_digest
                                or decision_quote["candidate_set_hash"] != _decision_candidate_set_hash(
                                    str(quoted_set_id), current, current_digest,
                                    set_ids if isinstance(set_ids, list) else [],
                                    set_candidate_hashes,
                                )):
                            raise StalePlan("decision quote no longer matches the current candidate")
                        validate_plan(data, plan)
                        preview = _preview_mpc_action(simulation, plan.action)
                        current_reservations = {
                            item.id: item for item in simulation.reservations
                        }
                        reservation_service_valid = all(
                            (reservation := current_reservations.get(item.reservation_id)) is not None
                            and reservation.pack_id is not None
                            and (assigned_pack := simulation.packs.get(reservation.pack_id)) is not None
                            and assigned_pack.available and not assigned_pack.quarantined
                            and assigned_pack.family == reservation.family
                            and item.feasible
                            for item in plan.reservations
                        )
                        if not preview.service_feasible or not reservation_service_valid:
                            raise InvalidPlan("selected candidate no longer meets the service feasibility gate")
                        entry = simulation.commit(preview, planned=True)
                    except StalePlan:
                        raise ApiError(409, "stale_candidate", "The MPC candidate no longer matches this snapshot.") from None
                    except (json.JSONDecodeError, InvalidPlan, InvalidPreview,
                            StalePreview, AlreadyCommitted) as error:
                        raise ApiError(409, "invalid_candidate", str(error)) from None
                    except ValueError as error:
                        raise ApiError(409, "mpc_input_invalid", str(error)) from None
                    strategy = MPC_STRATEGY
                    consumed = connection.execute(
                        "UPDATE decision_quotes SET status = 'committed', step_idempotency_key = ? "
                        "WHERE decision_id = ? AND status = 'issued'",
                        (body.idempotency_key, body.decision_id),
                    ).rowcount
                    if consumed != 1:
                        raise ApiError(409, "decision_already_used", "The decision ID was consumed by another step.")
                entry = replace(
                    entry,
                    cursor=cursor,
                    virtual_time=_virtual_time(APPENDIX_A_MPC_PROFILE, cursor),
                    buy_price_brl_per_kwh=simulation.buy_price_brl_per_kwh,
                    sell_price_brl_per_kwh=simulation.sell_price_brl_per_kwh,
                    tariff_profile_version=APPENDIX_A_MPC_PROFILE.version,
                )
                simulation.ledger[-1] = entry
                next_cursor = cursor + 1
                state.update(_state_from_simulation(simulation, state["ledger"]))
                state["cursor"] = next_cursor
                overrides = state.get("tariff_overrides", {})
                if isinstance(overrides, dict):
                    state["tariff_overrides"] = {
                        interval: value for interval, value in overrides.items()
                        if isinstance(interval, str) and interval.isdecimal()
                        and int(interval) >= next_cursor
                    }
                state["tariff_profile_version"] = APPENDIX_A_MPC_PROFILE.version
                if next_cursor < REPLAY_INTERVALS:
                    state["settings"]["buy_price_brl_per_kwh"] = APPENDIX_A_MPC_PROFILE.buy_prices_brl_per_kwh[next_cursor]  # type: ignore[index]
                    state["settings"]["sell_price_brl_per_kwh"] = APPENDIX_A_MPC_PROFILE.sell_prices_brl_per_kwh[next_cursor]  # type: ignore[index]
                state["execution_strategy"] = strategy
                version = current + 1
                response = {
                    "run_id": run_key,
                    "status": "completed" if next_cursor == REPLAY_INTERVALS else "running",
                    "cursor": next_cursor,
                    "virtual_time": _virtual_time(APPENDIX_A_MPC_PROFILE, next_cursor),
                    "strategy": strategy,
                    "candidate_id": selected_candidate_id,
                    "decision_id": body.decision_id,
                    "snapshot_version": version,
                    "ledger_entry": asdict(entry),
                    "metrics": _metrics(state),
                }
                status = 200
                connection.execute(
                    "UPDATE runs SET snapshot_version = ?, state_json = ? WHERE run_id = ?",
                    (version, _json(state), run_key),
                )
                _trace(connection, run_key, "step.committed", version, {
                    "strategy": strategy,
                    "candidate_id": selected_candidate_id,
                    "decision_id": body.decision_id,
                    "mode": entry.mode,
                    "cursor": cursor,
                    "virtual_time": entry.virtual_time,
                    "tariff_profile_version": APPENDIX_A_MPC_PROFILE.version,
                    "buy_price_brl_per_kwh": entry.buy_price_brl_per_kwh,
                    "sell_price_brl_per_kwh": entry.sell_price_brl_per_kwh,
                    "import_kwh": entry.import_kwh,
                    "export_kwh": entry.export_kwh,
                    "margin_brl": entry.margin_brl,
                })
                if candidate is not None:
                    connection.execute(
                        "UPDATE candidates SET status = 'consumed' "
                        "WHERE candidate_id = ? AND status = 'valid'", (selected_candidate_id,)
                    )
                    connection.execute(
                        "UPDATE candidate_sets SET status = 'consumed' "
                        "WHERE candidate_set_id = ? AND status = 'valid'", (quoted_set_id,)
                    )
                connection.execute(
                    "UPDATE candidates SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid' AND candidate_id != ?",
                    (run_key, selected_candidate_id or ""),
                )
                connection.execute(
                    "UPDATE candidate_sets SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid' AND candidate_set_id != ?",
                    (run_key, quoted_set_id if candidate is not None else ""),
                )
                connection.execute(
                    "UPDATE decision_quotes SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'issued'", (run_key,)
                )
                _complete_command(connection, command_id, fencing_token, status, response)
        return JSONResponse(status_code=status, content=response)

    @app.get("/v1/runs/{run_id}/trace")
    def get_trace(run_id: uuid.UUID, after: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0):
        run_key = str(run_id)
        with store.connection() as connection:
            _row_or_404(connection, run_key)
            rows = connection.execute(
                "SELECT event_json FROM trace WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT 100",
                (run_key, after),
            ).fetchall()
        items = [json.loads(row["event_json"]) for row in rows]
        return {"items": items, "next_after": items[-1]["seq"] if items else after}

    @app.get("/v1/runs/{run_id}/report")
    def get_report(
        run_id: uuid.UUID,
        report_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    ):
        run_key = str(run_id)
        with store.connection() as connection:
            run = _run_view(_row_or_404(connection, run_key))
            rows = connection.execute(
                "SELECT event_json FROM trace WHERE run_id = ? ORDER BY seq", (run_key,)
            ).fetchall()
        report = {
            **run,
            "strategy": run["strategy"],
            "units": {"energy": "kWh", "power": "kW", "margin": "BRL"},
            "trace_id": run_key,
            "trace": [json.loads(row["event_json"]) for row in rows],
        }
        if report_format == "csv":
            return Response(
                content=_report_csv(report),
                media_type="text/csv",
                headers={
                    "Content-Disposition": f'attachment; filename="swapgrid-report-{run_key[:8]}.csv"'
                },
            )
        return report

    if configured_static_dir.is_dir() and (configured_static_dir / "index.html").is_file():
        static_root = configured_static_dir.resolve()

        def static_response(request: Request, web_path: str = ""):
            normalized_path = web_path.lstrip("/")
            if normalized_path == "v1" or normalized_path.startswith("v1/"):
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            target = (static_root / normalized_path).resolve()
            try:
                target.relative_to(static_root)
            except ValueError:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            if target.is_dir():
                if normalized_path and not request.url.path.endswith("/"):
                    return RedirectResponse(f"{request.url.path}/", status_code=307)
                index_file = target / "index.html"
                if index_file.is_file():
                    return FileResponse(index_file)
            if target.is_file():
                return FileResponse(target)
            if Path(normalized_path).suffix:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            return FileResponse(static_root / "index.html")

        app.add_api_route("/", static_response, methods=["GET"], include_in_schema=False)
        app.add_api_route("/{web_path:path}", static_response, methods=["GET"], include_in_schema=False)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("API_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        log_level="info",
    )
