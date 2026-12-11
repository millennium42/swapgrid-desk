"""Deterministic 8-hour MPC over an explicitly known tariff vector."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from numbers import Real
from time import perf_counter

from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from simulation import Pack


STEP_HOURS = 0.25
HORIZON_STEPS = 32
MAX_PACKS = 24
_TOL = 1e-7
SOLVER_TIME_LIMIT_SECONDS = 2.0
SOLVER_TIME_LIMIT_MS = int(SOLVER_TIME_LIMIT_SECONDS * 1000)
_SOLVER_VERIFIED_MESSAGE = "HiGHS optimal status verified."


class InvalidPlan(ValueError):
    """The plan fails independent physical or accounting checks."""


class StalePlan(ValueError):
    """The plan was produced for a different input version or snapshot."""


class PlanningError(RuntimeError):
    """The MILP solver did not produce a validated optimum."""

    def __init__(self, solver_status: str, elapsed_ms: int) -> None:
        self.solver_status = solver_status
        self.elapsed_ms = max(0, int(elapsed_ms))
        self.time_limit_ms = SOLVER_TIME_LIMIT_MS
        self.code = (
            "solver_budget_exceeded"
            if solver_status == "TIME_LIMIT"
            else "planner_unavailable"
        )
        super().__init__("The MILP solver did not return a validated optimal solution.")


@dataclass(frozen=True)
class FirmReservation:
    id: str
    family: str
    pack_id: str
    due_step: int
    min_energy_kwh: float


@dataclass(frozen=True)
class MPCInput:
    version: int
    packs: tuple[Pack, ...]
    reservations: tuple[FirmReservation, ...]
    site_import_kw: float
    site_export_kw: float
    known_buy_prices_brl_per_kwh: tuple[float, ...]
    known_sell_prices_brl_per_kwh: tuple[float, ...]
    export_fee_brl_per_kwh: float = 0.0
    wear_brl_per_dc_kwh: float = 0.06

    def __post_init__(self) -> None:
        packs = tuple(self.packs)
        reservations = tuple(self.reservations)
        if any(not isinstance(pack, Pack) for pack in packs):
            raise ValueError("packs must use the simulation.Pack model")
        if any(not isinstance(item, FirmReservation) for item in reservations):
            raise ValueError("reservations must use FirmReservation")
        if (any(not isinstance(pack.id, str) for pack in packs)
                or any(not isinstance(item.id, str) or not isinstance(item.family, str)
                       or not isinstance(item.pack_id, str) or type(item.due_step) is not int
                       for item in reservations)):
            raise ValueError("pack and reservation IDs/families must be strings")
        object.__setattr__(self, "packs", tuple(sorted(packs, key=lambda p: p.id)))
        object.__setattr__(self, "reservations", tuple(sorted(
            reservations, key=lambda r: (r.due_step, r.id)
        )))
        object.__setattr__(self, "known_buy_prices_brl_per_kwh",
                           tuple(self.known_buy_prices_brl_per_kwh))
        object.__setattr__(self, "known_sell_prices_brl_per_kwh",
                           tuple(self.known_sell_prices_brl_per_kwh))
        _validate_input(self)


@dataclass(frozen=True)
class PackPower:
    pack_id: str
    charge_kw: float
    discharge_kw: float


@dataclass(frozen=True)
class StepAction:
    packs: tuple[PackPower, ...]
    import_kw: float
    export_kw: float


@dataclass(frozen=True)
class Economics:
    purchase_cost_brl: float
    sale_revenue_brl: float
    export_fees_brl: float
    synthetic_wear_brl: float
    net_margin_brl: float


@dataclass(frozen=True)
class ReserveStatus:
    reservation_id: str
    pack_id: str
    due_step: int
    required_energy_kwh: float
    energy_at_deadline_kwh: float
    shortfall_kwh: float
    feasible: bool


@dataclass(frozen=True)
class MPCPlan:
    input_version: int
    input_hash: str
    action: StepAction
    action_economics: Economics
    horizon_economics: Economics
    reservations: tuple[ReserveStatus, ...]
    hold_reserves_feasible: bool
    solver: str
    scipy_version: str
    highs_version: str
    solver_status: str
    solver_solve_elapsed_ms: tuple[int, ...]
    solver_time_limit_ms: int
    solver_message: str


@dataclass(frozen=True)
class _SolverRun:
    result: object
    status: str
    elapsed_ms: int


@dataclass(frozen=True)
class PlannedCandidate:
    criterion_id: str
    criterion_label: str
    rationale: str
    plan: MPCPlan


@dataclass(frozen=True)
class CandidateOmission:
    criterion_id: str
    reason_code: str
    detail: str


@dataclass(frozen=True)
class MPCPlanSet:
    candidates: tuple[PlannedCandidate, ...]
    omissions: tuple[CandidateOmission, ...]


@dataclass
class _Model:
    objective: list[float]
    lower: list[float]
    upper: list[float]
    integrality: list[int]
    rows: list[dict[int, float]]
    row_lower: list[float]
    row_upper: list[float]
    charge: dict[str, list[int]]
    discharge: dict[str, list[int]]
    energy: dict[str, list[int]]
    slack: dict[str, int]


def _finite(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _effective_capacity(pack: Pack) -> float:
    return pack.energy_kwh if pack.max_energy_kwh is None else pack.max_energy_kwh


def _validate_input(data: MPCInput) -> None:
    if type(data.version) is not int or data.version < 0:
        raise ValueError("version must be a non-negative integer")
    if not 1 <= len(data.packs) <= MAX_PACKS or len({p.id for p in data.packs}) != len(data.packs):
        raise ValueError("MPC supports 1 to 24 packs with unique IDs")
    if len(data.reservations) > MAX_PACKS:
        raise ValueError("MPC supports at most 24 firm reservations")
    if len(data.known_buy_prices_brl_per_kwh) != HORIZON_STEPS or len(
        data.known_sell_prices_brl_per_kwh
    ) != HORIZON_STEPS:
        raise ValueError("known tariff vectors must have exactly 32 intervals")
    limits_and_costs = (data.site_import_kw, data.site_export_kw,
                        data.export_fee_brl_per_kwh, data.wear_brl_per_dc_kwh)
    tariffs = (*data.known_buy_prices_brl_per_kwh,
               *data.known_sell_prices_brl_per_kwh)
    if not all(_finite(value) for value in (*limits_and_costs, *tariffs)):
        raise ValueError("limits, costs, and known tariffs must be finite numbers")
    if min(limits_and_costs) < 0:
        raise ValueError("limits, fees, and wear costs must be non-negative")

    for pack in data.packs:
        values = (pack.energy_kwh, pack.min_residual_kwh, pack.max_export_kw,
                  pack.eta_discharge, pack.max_charge_kw, pack.eta_charge)
        if pack.max_energy_kwh is not None:
            values += (pack.max_energy_kwh,)
        if (not pack.id or not isinstance(pack.family, str) or not pack.family
                or not isinstance(pack.available, bool) or not all(_finite(value) for value in values)
                or pack.energy_kwh < 0 or pack.min_residual_kwh < 0
                or pack.min_residual_kwh > pack.energy_kwh
                or pack.max_export_kw < 0 or pack.max_charge_kw < 0
                or not 0 < pack.eta_discharge <= 1 or not 0 < pack.eta_charge <= 1
                or _effective_capacity(pack) < pack.energy_kwh
                or (pack.max_charge_kw > 0 and pack.max_energy_kwh is None)):
            raise ValueError(f"invalid physical limits for pack {pack.id!r}")

    ids: set[str] = set()
    reserved_packs: set[str] = set()
    packs = {p.id: p for p in data.packs}
    for item in data.reservations:
        if (not item.id or item.id in ids or item.pack_id not in packs
                or not item.family or packs[item.pack_id].family != item.family
                or item.pack_id in reserved_packs
                or type(item.due_step) is not int or not 1 <= item.due_step <= HORIZON_STEPS
                or not _finite(item.min_energy_kwh) or item.min_energy_kwh < 0):
            raise ValueError("reservations need unique IDs/packs, a 1-32 deadline, and valid energy")
        ids.add(item.id)
        reserved_packs.add(item.pack_id)


def input_hash(data: MPCInput) -> str:
    """Hash every modeled input, including only the prices supplied as known."""
    payload = {
        "schema": 1,
        "version": data.version,
        "packs": [asdict(pack) for pack in data.packs],
        "reservations": [asdict(item) for item in data.reservations],
        "site_import_kw": data.site_import_kw,
        "site_export_kw": data.site_export_kw,
        "known_buy_prices_brl_per_kwh": data.known_buy_prices_brl_per_kwh,
        "known_sell_prices_brl_per_kwh": data.known_sell_prices_brl_per_kwh,
        "export_fee_brl_per_kwh": data.export_fee_brl_per_kwh,
        "wear_brl_per_dc_kwh": data.wear_brl_per_dc_kwh,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _reservation_capacity(data: MPCInput) -> dict[str, ReserveStatus]:
    """Check reserve reachability with earliest-deadline charging, independent of MILP."""
    packs = {pack.id: pack for pack in data.packs}
    energy = {pack.id: pack.energy_kwh for pack in data.packs}
    reached: dict[str, float] = {}
    for step in range(1, HORIZON_STEPS + 1):
        site_left = data.site_import_kw
        for item in data.reservations:
            if item.due_step < step:
                continue
            pack = packs[item.pack_id]
            if energy[pack.id] >= item.min_energy_kwh or not pack.available:
                continue
            headroom = _effective_capacity(pack) - energy[pack.id]
            power = min(pack.max_charge_kw, site_left,
                        max(0.0, item.min_energy_kwh - energy[pack.id])
                        / (pack.eta_charge * STEP_HOURS))
            power = min(power, headroom / (pack.eta_charge * STEP_HOURS))
            if power > 0:
                energy[pack.id] += power * pack.eta_charge * STEP_HOURS
                site_left -= power
        for item in data.reservations:
            if item.due_step == step:
                reached[item.id] = energy[item.pack_id]
    return {
        item.id: ReserveStatus(
            item.id, item.pack_id, item.due_step, item.min_energy_kwh,
            reached[item.id], max(0.0, item.min_energy_kwh - reached[item.id]),
            reached[item.id] + _TOL >= item.min_energy_kwh,
        )
        for item in data.reservations
    }


def _build_model(
    data: MPCInput,
    baseline_reserves: dict[str, ReserveStatus],
    objective_criterion: str = "ADJUSTED_MARGIN",
) -> _Model:
    if objective_criterion not in {"SERVICE_CONSERVATIVE", "ADJUSTED_MARGIN"}:
        raise ValueError("unsupported MPC objective criterion")
    lower: list[float] = []
    upper: list[float] = []
    integrality: list[int] = []
    objective: list[float] = []
    rows: list[dict[int, float]] = []
    row_lower: list[float] = []
    row_upper: list[float] = []

    def variable(lo: float, hi: float, integer: int = 0) -> int:
        index = len(lower)
        lower.append(lo)
        upper.append(hi)
        integrality.append(integer)
        objective.append(0.0)
        return index

    def constraint(coefficients: dict[int, float], lo: float = -math.inf,
                   hi: float = math.inf) -> None:
        rows.append({index: value for index, value in coefficients.items() if value})
        row_lower.append(lo)
        row_upper.append(hi)

    reserved_ids = {item.pack_id for item in data.reservations}
    charge = {pack.id: [variable(0.0, pack.max_charge_kw if pack.available else 0.0)
                        for _ in range(HORIZON_STEPS)] for pack in data.packs}
    discharge = {
        pack.id: [variable(0.0, pack.max_export_kw
                           if pack.available and pack.id not in reserved_ids else 0.0)
                  for _ in range(HORIZON_STEPS)]
        for pack in data.packs
    }
    energy: dict[str, list[int]] = {}
    for pack in data.packs:
        cap = _effective_capacity(pack)
        energy[pack.id] = [variable(pack.energy_kwh, pack.energy_kwh)] + [
            variable(pack.min_residual_kwh, cap) for _ in range(HORIZON_STEPS)
        ]
        lower[energy[pack.id][-1]] = max(lower[energy[pack.id][-1]], pack.energy_kwh)

    pack_mode: dict[str, list[int]] = {
        pack.id: [variable(0.0, 1.0, 1) for _ in range(HORIZON_STEPS)]
        for pack in data.packs
    }
    grid_import_mode = [variable(0.0, 1.0, 1) for _ in range(HORIZON_STEPS)]
    slack = {
        item.id: variable(0.0, max(0.0, item.min_energy_kwh
                                   - next(p for p in data.packs if p.id == item.pack_id).energy_kwh))
        for item in data.reservations if not baseline_reserves[item.id].feasible
    }

    for pack in data.packs:
        for step in range(HORIZON_STEPS):
            c = charge[pack.id][step]
            d = discharge[pack.id][step]
            mode = pack_mode[pack.id][step]
            constraint({c: 1.0, mode: -pack.max_charge_kw}, hi=0.0)
            constraint({d: 1.0, mode: pack.max_export_kw}, hi=pack.max_export_kw)
            constraint({energy[pack.id][step + 1]: 1.0,
                        energy[pack.id][step]: -1.0,
                        c: -STEP_HOURS * pack.eta_charge,
                        d: STEP_HOURS / pack.eta_discharge}, lo=0.0, hi=0.0)
            if objective_criterion == "SERVICE_CONSERVATIVE":
                objective[c] += STEP_HOURS * pack.eta_charge
                objective[d] += STEP_HOURS / pack.eta_discharge
            else:
                objective[c] += STEP_HOURS * (
                    data.known_buy_prices_brl_per_kwh[step]
                    + data.wear_brl_per_dc_kwh * pack.eta_charge
                )
                objective[d] += STEP_HOURS * (
                    -data.known_sell_prices_brl_per_kwh[step]
                    + data.export_fee_brl_per_kwh
                    + data.wear_brl_per_dc_kwh / pack.eta_discharge
                )

    for step in range(HORIZON_STEPS):
        grid_mode = grid_import_mode[step]
        constraint({**{charge[pack.id][step]: 1.0 for pack in data.packs},
                    grid_mode: -data.site_import_kw}, hi=0.0)
        constraint({**{discharge[pack.id][step]: 1.0 for pack in data.packs},
                    grid_mode: data.site_export_kw}, hi=data.site_export_kw)

    for item in data.reservations:
        coefficients = {energy[item.pack_id][item.due_step]: 1.0}
        if item.id in slack:
            coefficients[slack[item.id]] = 1.0
        constraint(coefficients, lo=item.min_energy_kwh)

    return _Model(objective, lower, upper, integrality, rows, row_lower, row_upper,
                  charge, discharge, energy, slack)


def _run(model: _Model, objective: list[float], slack_limit: float | None = None) -> _SolverRun:
    rows = list(model.rows)
    lower = list(model.row_lower)
    upper = list(model.row_upper)
    if slack_limit is not None:
        rows.append({index: 1.0 for index in model.slack.values()})
        lower.append(-math.inf)
        upper.append(slack_limit)
    row_indices: list[int] = []
    column_indices: list[int] = []
    values: list[float] = []
    for row_index, row in enumerate(rows):
        for column_index, value in row.items():
            row_indices.append(row_index)
            column_indices.append(column_index)
            values.append(value)
    matrix = coo_matrix((values, (row_indices, column_indices)),
                        shape=(len(rows), len(model.lower))).tocsc()
    started = perf_counter()
    try:
        result = milp(
            objective,
            integrality=model.integrality,
            bounds=Bounds(model.lower, model.upper),
            constraints=LinearConstraint(matrix, lower, upper),
            options={"disp": False, "time_limit": SOLVER_TIME_LIMIT_SECONDS},
        )
    except Exception:
        elapsed_seconds = perf_counter() - started
        elapsed_ms = round(elapsed_seconds * 1000)
        status = "TIME_LIMIT" if elapsed_seconds > SOLVER_TIME_LIMIT_SECONDS else "SOLVER_ERROR"
        raise PlanningError(status, elapsed_ms) from None
    elapsed_seconds = perf_counter() - started
    elapsed_ms = round(elapsed_seconds * 1000)
    if elapsed_seconds > SOLVER_TIME_LIMIT_SECONDS:
        raise PlanningError("TIME_LIMIT", elapsed_ms)
    status_by_code = {
        0: "OPTIMAL",
        1: "TIME_LIMIT",
        2: "INFEASIBLE",
        3: "UNBOUNDED",
        4: "SOLVER_ERROR",
    }
    status = status_by_code.get(getattr(result, "status", None), "NON_OPTIMAL")
    solution = getattr(result, "x", None)
    try:
        complete_solution = solution is not None and len(solution) == len(model.lower)
    except TypeError:
        complete_solution = False
    if status == "OPTIMAL":
        if not complete_solution:
            status = "INCOMPLETE"
        elif getattr(result, "success", False) is not True:
            status = "NON_OPTIMAL"
    if status != "OPTIMAL":
        raise PlanningError(status, elapsed_ms)
    return _SolverRun(result, status, elapsed_ms)


def _versions() -> tuple[str, str]:
    import scipy

    try:
        from scipy.optimize._highspy import _core
    except ImportError:
        from scipy.optimize._highs import _highs_constants as _core
    version = ".".join(str(getattr(_core, field)) for field in (
        "HIGHS_VERSION_MAJOR", "HIGHS_VERSION_MINOR", "HIGHS_VERSION_PATCH"
    ))
    return scipy.__version__, version


def _economics(data: MPCInput, action: StepAction, step: int) -> Economics:
    powers = {p.pack_id: p for p in action.packs}
    packs = {p.id: p for p in data.packs}
    purchase = action.import_kw * STEP_HOURS * data.known_buy_prices_brl_per_kwh[step]
    sale = action.export_kw * STEP_HOURS * data.known_sell_prices_brl_per_kwh[step]
    fees = action.export_kw * STEP_HOURS * data.export_fee_brl_per_kwh
    wear = STEP_HOURS * data.wear_brl_per_dc_kwh * sum(
        packs[pack_id].eta_charge * power.charge_kw
        + power.discharge_kw / packs[pack_id].eta_discharge
        for pack_id, power in powers.items()
    )
    return Economics(purchase, sale, fees, wear, sale - purchase - fees - wear)


def _close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=1e-8, abs_tol=_TOL)


def _check_action(data: MPCInput, action: StepAction, start_energy: dict[str, float],
                  step: int) -> tuple[dict[str, float], Economics]:
    if (not isinstance(action, StepAction) or not isinstance(action.packs, tuple)
            or len(action.packs) != len(data.packs)
            or not all(isinstance(power, PackPower) for power in action.packs)):
        raise InvalidPlan("an action must include each pack exactly once")
    expected_ids = [pack.id for pack in data.packs]
    if [power.pack_id for power in action.packs] != expected_ids:
        raise InvalidPlan("pack actions must match the snapshot pack IDs and order")
    if not _finite(action.import_kw) or not _finite(action.export_kw):
        raise InvalidPlan("site powers must be finite")
    if action.import_kw < 0 or action.export_kw < 0:
        raise InvalidPlan("site powers must be non-negative")

    reserved_ids = {item.pack_id for item in data.reservations}
    import_kw = 0.0
    export_kw = 0.0
    next_energy: dict[str, float] = {}
    for pack, power in zip(data.packs, action.packs):
        if (not _finite(power.charge_kw) or not _finite(power.discharge_kw)
                or power.charge_kw < 0 or power.discharge_kw < 0):
            raise InvalidPlan("pack powers must be finite and non-negative")
        if power.charge_kw > _TOL and power.discharge_kw > _TOL:
            raise InvalidPlan("a pack cannot charge and discharge in one interval")
        if (power.charge_kw > pack.max_charge_kw + _TOL
                or power.discharge_kw > pack.max_export_kw + _TOL
                or (not pack.available and max(power.charge_kw, power.discharge_kw) > _TOL)
                or (pack.id in reserved_ids and power.discharge_kw > _TOL)
                or (power.charge_kw > _TOL and pack.max_energy_kwh is None)):
            raise InvalidPlan(f"pack power or availability limit exceeded for {pack.id}")
        energy = start_energy[pack.id] + STEP_HOURS * (
            pack.eta_charge * power.charge_kw - power.discharge_kw / pack.eta_discharge
        )
        cap = _effective_capacity(pack)
        if energy < pack.min_residual_kwh - _TOL or energy > cap + _TOL:
            raise InvalidPlan(f"energy limit exceeded for pack {pack.id}")
        next_energy[pack.id] = energy
        import_kw += power.charge_kw
        export_kw += power.discharge_kw

    if not _close(action.import_kw, import_kw) or not _close(action.export_kw, export_kw):
        raise InvalidPlan("site powers do not equal the sum of pack powers")
    if (import_kw > data.site_import_kw + _TOL
            or export_kw > data.site_export_kw + _TOL):
        raise InvalidPlan("site power limit exceeded")
    if import_kw > _TOL and export_kw > _TOL:
        raise InvalidPlan("site cannot import and export in the same interval")
    return next_energy, _economics(data, action, step)


def _action_from_solution(data: MPCInput, model: _Model, values: list[float], step: int) -> StepAction:
    powers = tuple(PackPower(pack.id, max(0.0, values[model.charge[pack.id][step]]),
                            max(0.0, values[model.discharge[pack.id][step]]))
                   for pack in data.packs)
    return StepAction(powers, sum(power.charge_kw for power in powers),
                      sum(power.discharge_kw for power in powers))


def _validate_candidate(data: MPCInput, model: _Model, values: list[float],
                        baseline: dict[str, ReserveStatus], result,
                        objective_criterion: str) -> tuple[
                            tuple[StepAction, ...], tuple[ReserveStatus, ...], Economics
                        ]:
    if not all(_finite(value) for value in values):
        raise InvalidPlan("solver returned a non-finite variable")
    current = {pack.id: pack.energy_kwh for pack in data.packs}
    for pack in data.packs:
        if not _close(values[model.energy[pack.id][0]], pack.energy_kwh):
            raise InvalidPlan(f"solver changed initial energy for pack {pack.id}")
    actions: list[StepAction] = []
    due_energy: dict[str, float] = {}
    total = Economics(0.0, 0.0, 0.0, 0.0, 0.0)
    for step in range(HORIZON_STEPS):
        action = _action_from_solution(data, model, values, step)
        current, _ = _check_action(data, action, current, step)
        for pack in data.packs:
            if not _close(current[pack.id], values[model.energy[pack.id][step + 1]]):
                raise InvalidPlan(f"energy balance mismatch for pack {pack.id}")
        actions.append(action)
        parts = _economics(data, action, step)
        total = Economics(
            total.purchase_cost_brl + parts.purchase_cost_brl,
            total.sale_revenue_brl + parts.sale_revenue_brl,
            total.export_fees_brl + parts.export_fees_brl,
            total.synthetic_wear_brl + parts.synthetic_wear_brl,
            total.net_margin_brl + parts.net_margin_brl,
        )
        for item in data.reservations:
            if item.due_step == step + 1:
                due_energy[item.id] = current[item.pack_id]
                if baseline[item.id].feasible and current[item.pack_id] + _TOL < item.min_energy_kwh:
                    raise InvalidPlan(f"feasible firm reservation {item.id} misses its deadline")
                slack = values[model.slack[item.id]] if item.id in model.slack else 0.0
                shortfall = max(0.0, item.min_energy_kwh - current[item.pack_id])
                if slack + _TOL < shortfall:
                    raise InvalidPlan(f"reserve slack understates shortfall for {item.id}")
    for pack in data.packs:
        if current[pack.id] + _TOL < pack.energy_kwh:
            raise InvalidPlan(f"terminal energy below starting inventory for pack {pack.id}")

    statuses = tuple(ReserveStatus(
        item.id, item.pack_id, item.due_step, item.min_energy_kwh,
        due_energy[item.id], max(0.0, item.min_energy_kwh - due_energy[item.id]),
        due_energy[item.id] + _TOL >= item.min_energy_kwh,
    ) for item in data.reservations)
    if objective_criterion == "ADJUSTED_MARGIN":
        if not _close(total.net_margin_brl, -float(result.fun)):
            raise InvalidPlan("independent economic check does not match the MILP objective")
    else:
        cycling_dc_kwh = sum(
            STEP_HOURS * sum(
                next(pack for pack in data.packs if pack.id == power.pack_id).eta_charge
                * power.charge_kw
                + power.discharge_kw
                / next(pack for pack in data.packs if pack.id == power.pack_id).eta_discharge
                for power in action.packs
            )
            for action in actions
        )
        if not _close(cycling_dc_kwh, float(result.fun)):
            raise InvalidPlan("independent DC-throughput check does not match the MILP objective")
    return tuple(actions), statuses, total


def plan_mpc(data: MPCInput, objective_criterion: str = "ADJUSTED_MARGIN") -> MPCPlan:
    """Solve a service-protected 32-step MILP and expose its validated first action."""
    if objective_criterion not in {"SERVICE_CONSERVATIVE", "ADJUSTED_MARGIN"}:
        raise ValueError("objective_criterion must be a supported deterministic MPC profile")
    baseline = _reservation_capacity(data)
    model = _build_model(data, baseline, objective_criterion)
    solve_elapsed_ms: list[int] = []
    if model.slack:
        reserve_objective = [0.0] * len(model.objective)
        for index in model.slack.values():
            reserve_objective[index] = 1.0
        reserve_solve = _run(model, reserve_objective)
        solve_elapsed_ms.append(reserve_solve.elapsed_ms)
        slack_limit = max(0.0, float(reserve_solve.result.fun)) + _TOL
        final_solve = _run(model, model.objective, slack_limit)
    else:
        final_solve = _run(model, model.objective)
    solve_elapsed_ms.append(final_solve.elapsed_ms)
    result = final_solve.result
    actions, reserves, horizon_economics = _validate_candidate(
        data, model, result.x.tolist(), baseline, result, objective_criterion
    )
    _, action_economics = _check_action(
        data, actions[0], {pack.id: pack.energy_kwh for pack in data.packs}, 0
    )
    scipy_version, highs_version = _versions()
    return MPCPlan(
        data.version, input_hash(data), actions[0], action_economics, horizon_economics,
        reserves,
        all(next(pack for pack in data.packs if pack.id == item.pack_id).energy_kwh
            >= item.min_energy_kwh for item in data.reservations),
        "scipy.optimize.milp / HiGHS", scipy_version, highs_version,
        final_solve.status, tuple(solve_elapsed_ms), SOLVER_TIME_LIMIT_MS,
        _SOLVER_VERIFIED_MESSAGE,
    )


def _same_first_action(left: StepAction, right: StepAction) -> bool:
    if (not _close(left.import_kw, right.import_kw)
            or not _close(left.export_kw, right.export_kw)
            or len(left.packs) != len(right.packs)):
        return False
    return all(
        first.pack_id == second.pack_id
        and _close(first.charge_kw, second.charge_kw)
        and _close(first.discharge_kw, second.discharge_kw)
        for first, second in zip(left.packs, right.packs)
    )


def plan_mpc_candidate_set(data: MPCInput) -> MPCPlanSet:
    """Build up to two distinct first-step alternatives under one snapshot hash."""
    candidates: list[PlannedCandidate] = []
    omissions: list[CandidateOmission] = []
    profiles = (
        (
            "SERVICE_CONSERVATIVE",
            "Service first · minimum DC throughput",
            "Minimize firm-reservation shortfall first, then minimize DC throughput over the horizon.",
        ),
        (
            "ADJUSTED_MARGIN",
            "Adjusted margin · service protected",
            "Maximize synthetic energy margin after fixing the lowest achievable firm-reservation shortfall.",
        ),
    )
    for criterion_id, label, rationale in profiles:
        plan = plan_mpc(data, criterion_id)
        if any(_same_first_action(candidate.plan.action, plan.action) for candidate in candidates):
            omissions.append(CandidateOmission(
                criterion_id, "DUPLICATE_FIRST_ACTION",
                "This criterion produced a first action already present in the same independently validated candidate set.",
            ))
            continue
        candidates.append(PlannedCandidate(criterion_id, label, rationale, plan))

    omissions.append(CandidateOmission(
        "OBSERVED_TARIFF_STRESS", "NO_STRESS_INPUTS",
        "The current snapshot supplies one deterministic tariff path and no uncertainty bounds or stress cases.",
    ))
    return MPCPlanSet(tuple(candidates), tuple(omissions))


def validate_plan(data: MPCInput, plan: MPCPlan) -> None:
    """Recheck snapshot identity, the proposed first action, and its accounting."""
    if not isinstance(plan, MPCPlan):
        raise InvalidPlan("expected an MPCPlan")
    if type(plan.input_version) is not int or not isinstance(plan.input_hash, str):
        raise InvalidPlan("plan version or input hash has an invalid type")
    if plan.input_version != data.version or plan.input_hash != input_hash(data):
        raise StalePlan("plan version or input hash differs from the current snapshot")
    if (not isinstance(plan.reservations, tuple)
            or not all(isinstance(item, ReserveStatus) for item in plan.reservations)):
        raise InvalidPlan("reservation claims have an invalid type")
    expected_reservations = {(r.id, r.pack_id, r.due_step, r.min_energy_kwh)
                             for r in data.reservations}
    if {(r.reservation_id, r.pack_id, r.due_step, r.required_energy_kwh)
            for r in plan.reservations} != expected_reservations:
        raise InvalidPlan("reservation claims do not match the snapshot")
    baseline = _reservation_capacity(data)
    packs = {pack.id: pack for pack in data.packs}
    for item in plan.reservations:
        if (not _finite(item.energy_at_deadline_kwh) or not _finite(item.shortfall_kwh)
                or item.energy_at_deadline_kwh < packs[item.pack_id].energy_kwh - _TOL
                or item.energy_at_deadline_kwh > baseline[item.reservation_id].energy_at_deadline_kwh + _TOL
                or not _close(item.shortfall_kwh,
                              max(0.0, item.required_energy_kwh - item.energy_at_deadline_kwh))
                or item.feasible != (item.energy_at_deadline_kwh + _TOL
                                     >= item.required_energy_kwh)
                or (baseline[item.reservation_id].feasible and not item.feasible)):
            raise InvalidPlan(f"reservation status failed independent checks: {item.reservation_id}")
    hold_reserves_feasible = all(
        packs[item.pack_id].energy_kwh >= item.min_energy_kwh for item in data.reservations
    )
    if plan.hold_reserves_feasible != hold_reserves_feasible:
        raise InvalidPlan("HOLD reserve status does not match the snapshot")
    if not isinstance(plan.horizon_economics, Economics):
        raise InvalidPlan("horizon economics have an invalid type")
    if not all(_finite(value) for value in asdict(plan.horizon_economics).values()):
        raise InvalidPlan("horizon economics must be finite")
    if not _close(
        plan.horizon_economics.net_margin_brl,
        plan.horizon_economics.sale_revenue_brl
        - plan.horizon_economics.purchase_cost_brl
        - plan.horizon_economics.export_fees_brl
        - plan.horizon_economics.synthetic_wear_brl,
    ):
        raise InvalidPlan("horizon economics do not balance")
    next_energy, economics = _check_action(
        data, plan.action, {pack.id: pack.energy_kwh for pack in data.packs}, 0
    )
    for item in plan.reservations:
        if item.due_step == 1 and not _close(
            item.energy_at_deadline_kwh, next_energy[item.pack_id]
        ):
            raise InvalidPlan(f"first action does not match reserve status: {item.reservation_id}")
    if not isinstance(plan.action_economics, Economics):
        raise InvalidPlan("first-action economics have an invalid type")
    if any(not _close(getattr(economics, name), getattr(plan.action_economics, name))
           for name in Economics.__dataclass_fields__):
        raise InvalidPlan("first-action economics do not match the independent calculation")
    if (plan.solver != "scipy.optimize.milp / HiGHS"
            or plan.solver_status != "OPTIMAL"
            or plan.solver_time_limit_ms != SOLVER_TIME_LIMIT_MS
            or not isinstance(plan.solver_solve_elapsed_ms, tuple)
            or any(type(value) is not int or value < 0
                   for value in plan.solver_solve_elapsed_ms)
            or plan.solver_message != _SOLVER_VERIFIED_MESSAGE
            or not isinstance(plan.scipy_version, str)
            or not isinstance(plan.highs_version, str)
            or not plan.scipy_version or not plan.highs_version):
        raise InvalidPlan("solver provenance is missing or does not identify HiGHS")
