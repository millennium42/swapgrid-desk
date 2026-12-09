"""Deterministic, synthetic one-step dispatch for Appendix A."""

from dataclasses import dataclass, replace
import math


class StalePreview(ValueError):
    pass


class InvalidPreview(ValueError):
    pass


class AlreadyCommitted(RuntimeError):
    pass


@dataclass(frozen=True)
class Pack:
    id: str
    family: str
    energy_kwh: float
    min_residual_kwh: float
    max_export_kw: float
    eta_discharge: float = 0.90
    available: bool = True


@dataclass(frozen=True)
class Reservation:
    id: str
    family: str
    due_at: str
    min_energy_kwh: float
    pack_id: str | None = None


@dataclass(frozen=True)
class Allocation:
    pack_id: str
    power_kw: float
    export_kwh: float
    energy_removed_kwh: float
    energy_after_kwh: float


@dataclass(frozen=True)
class Preview:
    version: int
    allocations: tuple[Allocation, ...]
    export_kwh: float
    margin_brl: float
    service_feasible: bool


@dataclass(frozen=True)
class LedgerEntry:
    version: int
    allocations: tuple[Allocation, ...]
    export_kwh: float
    margin_brl: float
    service_feasible: bool


class Simulation:
    """One 15-minute synthetic step; reserved packs cannot be exported."""

    def __init__(
        self,
        packs: tuple[Pack, ...],
        reservations: tuple[Reservation, ...],
        *,
        step_hours: float = 0.25,
        site_export_kw: float = 3.0,
        sell_price_brl_per_kwh: float = 1.20,
        export_fee_brl_per_kwh: float = 0.0,
        wear_brl_per_dc_kwh: float = 0.06,
    ) -> None:
        values = (step_hours, site_export_kw, sell_price_brl_per_kwh,
                  export_fee_brl_per_kwh, wear_brl_per_dc_kwh)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("simulation values must be finite")
        if step_hours <= 0 or min(site_export_kw, sell_price_brl_per_kwh,
                                  export_fee_brl_per_kwh, wear_brl_per_dc_kwh) < 0:
            raise ValueError("step must be positive and limits/costs non-negative")

        self.packs = {pack.id: pack for pack in packs}
        if not self.packs or len(self.packs) != len(packs):
            raise ValueError("packs must have unique IDs")
        for pack in packs:
            numbers = (pack.energy_kwh, pack.min_residual_kwh,
                       pack.max_export_kw, pack.eta_discharge)
            if not pack.id or not pack.family or not all(math.isfinite(n) for n in numbers):
                raise ValueError("pack fields must be named and finite")
            if (pack.energy_kwh < 0 or pack.min_residual_kwh < 0
                    or pack.min_residual_kwh > pack.energy_kwh
                    or pack.max_export_kw < 0
                    or not 0 < pack.eta_discharge <= 1):
                raise ValueError(f"invalid physical limits for pack {pack.id}")

        self.reservations = list(reservations)
        self._validate_reservations(self.reservations)
        self.step_hours = step_hours
        self.site_export_kw = site_export_kw
        self.sell_price_brl_per_kwh = sell_price_brl_per_kwh
        self.export_fee_brl_per_kwh = export_fee_brl_per_kwh
        self.wear_brl_per_dc_kwh = wear_brl_per_dc_kwh
        self.version = 0
        self.committed = False
        self.ledger: list[LedgerEntry] = []

    def _validate_reservations(self, reservations: list[Reservation]) -> None:
        ids: set[str] = set()
        assigned: set[str] = set()
        for reservation in reservations:
            if (not reservation.id or reservation.id in ids
                    or not reservation.family or not reservation.due_at
                    or not math.isfinite(reservation.min_energy_kwh)
                    or reservation.min_energy_kwh < 0):
                raise ValueError("reservation IDs and requirements must be valid")
            ids.add(reservation.id)
            if reservation.pack_id is not None:
                pack = self.packs.get(reservation.pack_id)
                if (pack is None or pack.family != reservation.family
                        or pack.id in assigned):
                    raise ValueError(f"invalid assignment for reservation {reservation.id}")
                assigned.add(pack.id)

    def _ensure_open(self) -> None:
        if self.committed:
            raise AlreadyCommitted("this step already has a ledger entry")

    def add_reservation(self, reservation: Reservation) -> None:
        """Apply a firm reservation event and bind the first compatible free pack."""
        self._ensure_open()
        if any(item.id == reservation.id for item in self.reservations):
            raise ValueError(f"duplicate reservation ID: {reservation.id}")
        updated = [*self.reservations, reservation]
        self._validate_reservations(updated)
        assigned = {item.pack_id for item in updated if item.pack_id is not None}
        if reservation.pack_id is None:
            pack = next((p for p in self.packs.values()
                         if p.available and p.id not in assigned
                         and p.family == reservation.family
                         and p.energy_kwh >= reservation.min_energy_kwh), None)
            if pack is not None:
                updated[-1] = replace(reservation, pack_id=pack.id)
        self.reservations = updated
        self.version += 1

    def set_pack_available(self, pack_id: str, available: bool) -> None:
        self._ensure_open()
        if pack_id not in self.packs:
            raise ValueError(f"unknown pack: {pack_id}")
        self.packs[pack_id] = replace(self.packs[pack_id], available=available)
        self.version += 1

    def preview(self) -> Preview:
        assigned = {item.pack_id for item in self.reservations if item.pack_id is not None}
        service_feasible = all(
            item.pack_id is not None
            and self.packs[item.pack_id].available
            and self.packs[item.pack_id].energy_kwh >= item.min_energy_kwh
            for item in self.reservations
        )
        allocations: list[Allocation] = []
        site_kw_left = self.site_export_kw
        if service_feasible:
            for pack in sorted(self.packs.values(), key=lambda item: item.id):
                if not pack.available or pack.id in assigned or site_kw_left <= 0:
                    continue
                residual_limited_kw = (
                    (pack.energy_kwh - pack.min_residual_kwh)
                    * pack.eta_discharge / self.step_hours
                )
                power_kw = min(pack.max_export_kw, site_kw_left, residual_limited_kw)
                if power_kw <= 0:
                    continue
                export_kwh = power_kw * self.step_hours
                removed_kwh = export_kwh / pack.eta_discharge
                allocations.append(Allocation(
                    pack_id=pack.id,
                    power_kw=power_kw,
                    export_kwh=export_kwh,
                    energy_removed_kwh=removed_kwh,
                    energy_after_kwh=pack.energy_kwh - removed_kwh,
                ))
                site_kw_left -= power_kw

        exported = sum(item.export_kwh for item in allocations)
        wear_throughput = sum(item.energy_removed_kwh for item in allocations)
        margin = (exported * (self.sell_price_brl_per_kwh - self.export_fee_brl_per_kwh)
                  - wear_throughput * self.wear_brl_per_dc_kwh)
        return Preview(self.version, tuple(allocations), exported, margin, service_feasible)

    def commit(self, preview: Preview) -> LedgerEntry:
        self._ensure_open()
        if preview.version != self.version:
            raise StalePreview("state changed after this preview")
        if preview != self.preview():
            raise InvalidPreview("preview does not match the current validated dispatch")
        if sum(item.power_kw for item in preview.allocations) > self.site_export_kw + 1e-12:
            raise InvalidPreview("site export limit exceeded")
        for allocation in preview.allocations:
            pack = self.packs[allocation.pack_id]
            if (allocation.power_kw > pack.max_export_kw + 1e-12
                    or allocation.energy_after_kwh < pack.min_residual_kwh - 1e-12
                    or allocation.energy_removed_kwh
                    != allocation.export_kwh / pack.eta_discharge):
                raise InvalidPreview(f"physical limit exceeded for pack {pack.id}")

        entry = LedgerEntry(preview.version, preview.allocations, preview.export_kwh,
                            preview.margin_brl, preview.service_feasible)
        for allocation in preview.allocations:
            self.packs[allocation.pack_id] = replace(
                self.packs[allocation.pack_id], energy_kwh=allocation.energy_after_kwh
            )
        self.ledger.append(entry)
        self.committed = True
        self.version += 1
        return entry
