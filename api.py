"""Loopback-only API for isolated, synthetic one-step runs."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import sqlite3
import threading
from typing import Annotated, Literal, Union
import uuid

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, StringConstraints

from mpc import (
    Economics,
    FirmReservation,
    InvalidPlan,
    MPCInput,
    MPCPlan,
    PackPower,
    PlanningError,
    ReserveStatus,
    StalePlan,
    StepAction,
    input_hash,
    plan_mpc,
    validate_plan,
)
from scenarios import APPENDIX_A_MPC_PROFILE, KnownTariffProfile, appendix_a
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
)


SCENARIO_ID = "appendix-a"
SCENARIO_VERSION = "2.0"
MAX_EVENTS = 96
BASELINE_STRATEGY = "deterministic-baseline"
MPC_STRATEGY = "deterministic-mpc"
LOCAL_WEB_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://localhost:4173",
]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable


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


class CreateRunRequest(StrictRequest):
    scenario_id: Literal["appendix-a"]
    version: Literal["2.0"]


class StepRequest(StrictRequest):
    expected_version: ExpectedVersion
    idempotency_key: IdempotencyKey
    candidate_id: Annotated[
        StrictStr,
        StringConstraints(
            min_length=36, max_length=36,
            pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        ),
    ] | None = None


class PlanRequest(StrictRequest):
    pass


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


EventRequest = Annotated[
    Union[ReservationEvent, PackAvailabilityEvent], Field(discriminator="type")
]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _simulation_from_state(state: dict[str, object]) -> Simulation:
    return Simulation(
        packs=tuple(Pack(**pack) for pack in state["packs"]),  # type: ignore[arg-type]
        reservations=tuple(Reservation(**item) for item in state["reservations"]),  # type: ignore[arg-type]
        **state["settings"],  # type: ignore[arg-type]
    )


def _state_from_simulation(simulation: Simulation) -> dict[str, object]:
    return {
        "packs": [asdict(pack) for pack in simulation.packs.values()],
        "reservations": [asdict(item) for item in simulation.reservations],
        "ledger": [asdict(item) for item in simulation.ledger],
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
    return {
        **_state_from_simulation(appendix_a()),
        "event_count": 0,
        "execution_strategy": BASELINE_STRATEGY,
    }


def _deadline_step(due_at: str, profile: KnownTariffProfile) -> int:
    # shortcut: deadlines use the synthetic 17:00 anchor; add run clocks when the runtime gains elapsed time.
    start_hour, start_minute = map(int, profile.start_at.split(":"))
    due_hour, due_minute = map(int, due_at.split(":"))
    start = start_hour * 60 + start_minute
    due = due_hour * 60 + due_minute
    offset = (due - start) % (24 * 60)
    if offset > len(profile.buy_prices_brl_per_kwh) * profile.interval_minutes:
        raise ValueError("reservation deadline falls outside the synthetic MPC horizon")
    if offset < profile.interval_minutes:
        raise ValueError("reservation deadline precedes the first complete MPC interval")
    step = offset // profile.interval_minutes
    return step


def _mpc_input(simulation: Simulation, version: int, profile: KnownTariffProfile) -> MPCInput:
    reservations = []
    for item in simulation.reservations:
        if item.pack_id is None:
            raise ValueError("MPC requires every firm reservation to have an assigned pack")
        reservations.append(FirmReservation(
            item.id, item.family, item.pack_id, _deadline_step(item.due_at, profile),
            item.min_energy_kwh,
        ))
    return MPCInput(
        version=version,
        packs=tuple(simulation.packs.values()),
        reservations=tuple(reservations),
        site_import_kw=simulation.site_import_kw,
        site_export_kw=simulation.site_export_kw,
        known_buy_prices_brl_per_kwh=profile.buy_prices_brl_per_kwh,
        known_sell_prices_brl_per_kwh=profile.sell_prices_brl_per_kwh,
        export_fee_brl_per_kwh=simulation.export_fee_brl_per_kwh,
        wear_brl_per_dc_kwh=simulation.wear_brl_per_dc_kwh,
    )


def _candidate_from_json(value: object) -> MPCPlan:
    try:
        if not isinstance(value, dict):
            raise TypeError("candidate must be an object")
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
            solver_message=value["solver_message"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidPlan("stored candidate is malformed") from error


def _preview_mpc_action(simulation: Simulation, action: StepAction) -> Preview:
    powers = {item.pack_id: item for item in action.packs}
    projected = {pack_id: pack.energy_kwh for pack_id, pack in simulation.packs.items()}
    charges: list[ChargeAllocation] = []
    exports: list[Allocation] = []
    for pack_id, pack in simulation.packs.items():
        power = powers[pack_id]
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
    return {
        "run_id": row["run_id"],
        "scenario_id": row["scenario_id"],
        "scenario_version": row["scenario_version"],
        "created_at": row["created_at"],
        "mode": "baseline",
        "strategy": strategy,
        "status": "committed" if state["ledger"] else "open",
        "snapshot_version": row["snapshot_version"],
        "step_hours": state["settings"]["step_hours"],
        "packs": state["packs"],
        "reservations": state["reservations"],
        "ledger": state["ledger"],
        "metrics": _metrics(state),
    }


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        with self._lock, self.connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    scenario_id TEXT NOT NULL,
                    scenario_version TEXT NOT NULL,
                    snapshot_version INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commands (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    idempotency_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS trace (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    seq INTEGER NOT NULL,
                    event_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    candidate_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    snapshot_version INTEGER NOT NULL,
                    input_hash TEXT NOT NULL,
                    profile_version TEXT NOT NULL,
                    candidate_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('valid', 'invalidated', 'consumed')),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidates_for_run
                    ON candidates(run_id, snapshot_version);
                """
            )
            connection.commit()

    def ready(self) -> bool:
        with self.connection() as connection:
            for table in ("runs", "commands", "trace", "candidates"):
                connection.execute(f"SELECT 1 FROM {table} LIMIT 0")
            return True


def _trace(connection: sqlite3.Connection, run_id: str, kind: str,
           version: int, details: dict[str, object]) -> dict[str, object]:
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


def _row_or_404(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise ApiError(404, "run_not_found", "Run not found.")
    return row


def _cached_command(connection: sqlite3.Connection, run_id: str, operation: str,
                    key: str, request_hash: str) -> tuple[int, dict[str, object]] | None:
    row = connection.execute(
        "SELECT operation, request_hash, status_code, response_json FROM commands "
        "WHERE run_id = ? AND idempotency_key = ?", (run_id, key)
    ).fetchone()
    if row is None:
        return None
    if row["operation"] != operation or row["request_hash"] != request_hash:
        raise ApiError(409, "idempotency_conflict", "Idempotency key was already used for a different request.")
    return row["status_code"], json.loads(row["response_json"])


def _save_command(connection: sqlite3.Connection, run_id: str, operation: str,
                  key: str, request_hash: str, status: int,
                  response: dict[str, object]) -> None:
    connection.execute(
        "INSERT INTO commands(run_id, idempotency_key, operation, request_hash, status_code, response_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, key, operation, request_hash, status, _json(response)),
    )


def _error_response(request: Request, status: int, code: str, message: str,
                    retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "code": code,
            "message": message,
            "retryable": retryable,
            "correlation_id": getattr(request.state, "correlation_id", str(uuid.uuid4())),
        },
    )


def create_app(db_path: Path | None = None) -> FastAPI:
    path = db_path or (Path.home() / ".swapgrid-desk" / "runs.sqlite3")
    store = Store(path)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.initialize()
        yield

    app = FastAPI(title="SwapGrid Desk Local API", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=LOCAL_WEB_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):
        request.state.correlation_id = str(uuid.uuid4())
        host = request.client.host if request.client else ""
        try:
            allowed = ipaddress.ip_address(host).is_loopback
        except ValueError:
            allowed = False
        if not allowed:
            return _error_response(request, 403, "loopback_only", "This API accepts loopback requests only.")
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, error: ApiError):
        return _error_response(request, error.status, error.code, error.message, error.retryable)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, _: RequestValidationError):
        return _error_response(request, 422, "invalid_request", "Request fields or types are invalid.")

    @app.exception_handler(sqlite3.Error)
    async def database_error_handler(request: Request, _: sqlite3.Error):
        return _error_response(request, 503, "storage_unavailable", "Local run storage is unavailable.", True)

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, _: Exception):
        return _error_response(request, 500, "internal_error", "The request could not be completed.")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        if not store.ready():
            raise ApiError(503, "not_ready", "Local run storage is unavailable.", True)
        return {"status": "ready"}

    @app.get("/v1/scenarios")
    def scenarios():
        return {
            "items": [{
                "id": SCENARIO_ID,
                "version": SCENARIO_VERSION,
                "summary": "Synthetic Appendix A battery dispatch; one 15-minute step.",
                "pack_count": 3,
                "max_events_per_run": MAX_EVENTS,
                "mpc_tariff_profile": asdict(APPENDIX_A_MPC_PROFILE),
            }]
        }

    @app.post("/v1/runs", status_code=201)
    def create_run(body: CreateRunRequest):
        run_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        state = _initial_state()
        with store.transaction() as connection:
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, body.scenario_id, body.version, 0, _json(state), now),
            )
            _trace(connection, run_id, "run.created", 0, {"scenario_id": body.scenario_id})
        return {
            "run_id": run_id,
            "scenario_id": body.scenario_id,
            "scenario_version": body.version,
            "mode": "baseline",
            "strategy": BASELINE_STRATEGY,
            "status": "open",
            "snapshot_version": 0,
            "step_hours": state["settings"]["step_hours"],  # type: ignore[index]
        }

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: uuid.UUID):
        with store.connection() as connection:
            return _run_view(_row_or_404(connection, str(run_id)))

    @app.post("/v1/runs/{run_id}/plan", status_code=201)
    def post_plan(run_id: uuid.UUID, _body: PlanRequest = PlanRequest()):
        run_key = str(run_id)
        with store.connection() as connection:
            row = _row_or_404(connection, run_key)
            state = json.loads(row["state_json"])
            if state["ledger"]:
                raise ApiError(409, "already_committed", "This run already has its single step committed.")
            version = row["snapshot_version"]
            simulation = _simulation_from_state(state)
        try:
            data = _mpc_input(simulation, version, APPENDIX_A_MPC_PROFILE)
            plan = plan_mpc(data)
        except (PlanningError, InvalidPlan):
            raise ApiError(503, "planner_unavailable", "The deterministic MPC planner could not produce a validated plan.", True) from None
        except ValueError as error:
            raise ApiError(409, "mpc_input_invalid", str(error)) from None

        candidate_id = str(uuid.uuid4())
        plan_data = asdict(plan)
        input_digest = input_hash(data)
        created_at = datetime.now(timezone.utc).isoformat()
        with store.transaction() as connection:
            current = _row_or_404(connection, run_key)
            if current["snapshot_version"] != version:
                raise ApiError(409, "version_conflict", "The snapshot changed while the plan was being calculated.")
            if json.loads(current["state_json"])["ledger"]:
                raise ApiError(409, "already_committed", "This run already has its single step committed.")
            connection.execute(
                "INSERT INTO candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (candidate_id, run_key, version, input_digest,
                 APPENDIX_A_MPC_PROFILE.version, _json(plan_data), "valid", created_at),
            )
            _trace(connection, run_key, "plan.created", version, {
                "candidate_id": candidate_id,
                "input_hash": input_digest,
                "profile_version": APPENDIX_A_MPC_PROFILE.version,
                "strategy": MPC_STRATEGY,
            })
        return JSONResponse(status_code=201, content={
            "candidate_id": candidate_id,
            "snapshot_version": version,
            "input_hash": input_digest,
            "profile_version": APPENDIX_A_MPC_PROFILE.version,
            "strategy": MPC_STRATEGY,
            "plan": plan_data,
        })

    @app.post("/v1/runs/{run_id}/events")
    def post_event(run_id: uuid.UUID, body: EventRequest):
        run_key = str(run_id)
        request_data = body.model_dump(mode="json")
        request_hash = hashlib.sha256(_json(request_data).encode()).hexdigest()
        response: dict[str, object]
        status: int
        with store.transaction() as connection:
            cached = _cached_command(connection, run_key, "event", body.idempotency_key, request_hash)
            if cached:
                status, response = cached
            else:
                row = _row_or_404(connection, run_key)
                state = json.loads(row["state_json"])
                current = row["snapshot_version"]
                if body.expected_version != current:
                    raise ApiError(409, "version_conflict", f"Expected version {body.expected_version}; current version is {current}.")
                if state["ledger"]:
                    raise ApiError(409, "already_committed", "This run already has its single step committed.")
                if state["event_count"] >= MAX_EVENTS:
                    raise ApiError(429, "event_limit_reached", "A run accepts at most 96 events.")
                simulation = _simulation_from_state(state)
                try:
                    if isinstance(body, ReservationEvent):
                        simulation.add_reservation(Reservation(
                            body.reservation_id, body.family, body.due_at,
                            float(body.min_energy_kwh), body.pack_id,
                        ))
                    else:
                        simulation.set_pack_available(body.pack_id, body.available)
                except ValueError as error:
                    raise ApiError(422, "invalid_event", str(error)) from None
                state.update(_state_from_simulation(simulation))
                state["event_count"] += 1
                connection.execute(
                    "UPDATE candidates SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid'", (run_key,)
                )
                version = current + 1
                response = {
                    "run_id": run_key,
                    "accepted": True,
                    "snapshot_version": version,
                    "event_type": body.type,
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
                _trace(connection, run_key, body.type, version, {
                    "event_type": body.type,
                    "payload": payload,
                })
                _save_command(connection, run_key, "event", body.idempotency_key,
                              request_hash, status, response)
        return JSONResponse(status_code=status, content=response)

    @app.post("/v1/runs/{run_id}/step")
    def post_step(run_id: uuid.UUID, body: StepRequest):
        run_key = str(run_id)
        request_data = body.model_dump(mode="json")
        request_hash = hashlib.sha256(_json(request_data).encode()).hexdigest()
        response: dict[str, object]
        status: int
        with store.transaction() as connection:
            cached = _cached_command(connection, run_key, "step", body.idempotency_key, request_hash)
            if cached:
                status, response = cached
            else:
                row = _row_or_404(connection, run_key)
                state = json.loads(row["state_json"])
                current = row["snapshot_version"]
                if body.expected_version != current:
                    raise ApiError(409, "version_conflict", f"Expected version {body.expected_version}; current version is {current}.")
                if state["ledger"]:
                    raise ApiError(409, "already_committed", "This run already has its single step committed.")
                simulation = _simulation_from_state(state)
                candidate = None
                strategy = BASELINE_STRATEGY
                if body.candidate_id is None:
                    entry = simulation.commit(simulation.preview())
                else:
                    candidate = connection.execute(
                        "SELECT * FROM candidates WHERE candidate_id = ? AND run_id = ?",
                        (body.candidate_id, run_key),
                    ).fetchone()
                    if (candidate is None or candidate["status"] != "valid"
                            or candidate["snapshot_version"] != current
                            or candidate["profile_version"] != APPENDIX_A_MPC_PROFILE.version):
                        raise ApiError(409, "stale_candidate", "The MPC candidate is missing or no longer matches this snapshot.")
                    try:
                        data = _mpc_input(simulation, current, APPENDIX_A_MPC_PROFILE)
                        plan = _candidate_from_json(json.loads(candidate["candidate_json"]))
                        if candidate["input_hash"] != input_hash(data):
                            raise StalePlan("candidate input hash differs from the current snapshot")
                        validate_plan(data, plan)
                        preview = _preview_mpc_action(simulation, plan.action)
                        entry = simulation.commit(preview, planned=True)
                    except StalePlan:
                        raise ApiError(409, "stale_candidate", "The MPC candidate no longer matches this snapshot.") from None
                    except (json.JSONDecodeError, InvalidPlan, InvalidPreview,
                            StalePreview, AlreadyCommitted) as error:
                        raise ApiError(409, "invalid_candidate", str(error)) from None
                    except ValueError as error:
                        raise ApiError(409, "mpc_input_invalid", str(error)) from None
                    strategy = MPC_STRATEGY
                state.update(_state_from_simulation(simulation))
                state["execution_strategy"] = strategy
                version = current + 1
                response = {
                    "run_id": run_key,
                    "status": "committed",
                    "strategy": strategy,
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
                    "candidate_id": body.candidate_id,
                    "mode": entry.mode,
                    "import_kwh": entry.import_kwh,
                    "export_kwh": entry.export_kwh,
                    "margin_brl": entry.margin_brl,
                })
                _save_command(connection, run_key, "step", body.idempotency_key,
                              request_hash, status, response)
                if candidate is not None:
                    connection.execute(
                        "UPDATE candidates SET status = 'consumed' "
                        "WHERE candidate_id = ? AND status = 'valid'", (body.candidate_id,)
                    )
                connection.execute(
                    "UPDATE candidates SET status = 'invalidated' "
                    "WHERE run_id = ? AND status = 'valid' AND candidate_id != ?",
                    (run_key, body.candidate_id or ""),
                )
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
    def get_report(run_id: uuid.UUID):
        run_key = str(run_id)
        with store.connection() as connection:
            run = _run_view(_row_or_404(connection, run_key))
            rows = connection.execute(
                "SELECT event_json FROM trace WHERE run_id = ? ORDER BY seq", (run_key,)
            ).fetchall()
        return {
            **run,
            "strategy": run["strategy"],
            "units": {"energy": "kWh", "power": "kW", "margin": "BRL"},
            "trace_id": run_key,
            "trace": [json.loads(row["event_json"]) for row in rows],
        }

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
