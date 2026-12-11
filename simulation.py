"""Deterministic, synthetic one-step dispatch for Appendix A."""

from dataclasses import dataclass, replace
import math
from numbers import Real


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
    max_charge_kw: float = 0.0
    eta_charge: float = 0.90
    max_energy_kwh: float | None = None
    quarantined: bool = False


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
class ChargeAllocation:
    pack_id: str
    power_kw: float
    import_kwh: float
    energy_added_kwh: float
    energy_after_kwh: float


@dataclass(frozen=True)
class Preview:
    version: int
    mode: str
    requested_charge: bool
    allocations: tuple[Allocation, ...]
    charge_allocations: tuple[ChargeAllocation, ...]
    import_kw: float
    import_kwh: float
    export_kw: float
    export_kwh: float
    margin_brl: float
    service_feasible: bool


@dataclass(frozen=True)
class LedgerEntry:
    version: int
    mode: str
    allocations: tuple[Allocation, ...]
    charge_allocations: tuple[ChargeAllocation, ...]
    import_kw: float
    import_kwh: float
    export_kw: float
    export_kwh: float
    margin_brl: float
    service_feasible: bool
    cursor: int | None = None
    virtual_time: str | None = None
    buy_price_brl_per_kwh: float | None = None
    sell_price_brl_per_kwh: float | None = None
    tariff_profile_version: str | None = None


@dataclass(frozen=True)
class SwapLedgerEntry:
    version: int
    reservation_id: str
    family: str
    delivered_pack_id: str
    delivered_energy_kwh: float
    returned_pack_id: str
    returned_energy_kwh: float
    cursor: int | None = None
    virtual_time: str | None = None


class Simulation:
    """One synthetic step; a firm reserve is charged before any export."""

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
        site_import_kw: float = 0.0,
        buy_price_brl_per_kwh: float = 1.60,
        swap_ledger: tuple[SwapLedgerEntry, ...] = (),
    ) -> None:
        values = (step_hours, site_export_kw, sell_price_brl_per_kwh,
                  export_fee_brl_per_kwh, wear_brl_per_dc_kwh,
                  site_import_kw, buy_price_brl_per_kwh)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("simulation values must be finite")
        if step_hours <= 0 or min(site_export_kw, export_fee_brl_per_kwh,
                                  wear_brl_per_dc_kwh, site_import_kw) < 0:
            raise ValueError("step must be positive and limits/costs non-negative")

        self.packs = {pack.id: pack for pack in packs}
        if not self.packs or len(self.packs) != len(packs):
            raise ValueError("packs must have unique IDs")
        for pack in packs:
            numbers = (pack.energy_kwh, pack.min_residual_kwh,
                       pack.max_export_kw, pack.eta_discharge,
                       pack.max_charge_kw, pack.eta_charge)
            if pack.max_energy_kwh is not None:
                numbers += (pack.max_energy_kwh,)
            if not pack.id or not pack.family or not all(math.isfinite(n) for n in numbers):
                raise ValueError("pack fields must be named and finite")
            if (pack.energy_kwh < 0 or pack.min_residual_kwh < 0
                    or pack.min_residual_kwh > pack.energy_kwh
                    or pack.max_export_kw < 0 or pack.max_charge_kw < 0
                    or type(pack.available) is not bool
                    or type(pack.quarantined) is not bool
                    or (pack.quarantined and pack.available)
                    or not 0 < pack.eta_discharge <= 1
                    or not 0 < pack.eta_charge <= 1
                    or (pack.max_energy_kwh is not None
                        and pack.max_energy_kwh < pack.energy_kwh)
                    or (pack.max_charge_kw > 0 and pack.max_energy_kwh is None)):
                raise ValueError(f"invalid physical limits for pack {pack.id}")

        self.reservations = list(reservations)
        self._validate_reservations(self.reservations)
        self.step_hours = step_hours
        self.site_export_kw = site_export_kw
        self.telemetry_expired = False
        self.site_import_kw = site_import_kw
        self.sell_price_brl_per_kwh = sell_price_brl_per_kwh
        self.buy_price_brl_per_kwh = buy_price_brl_per_kwh
        self.export_fee_brl_per_kwh = export_fee_brl_per_kwh
        self.wear_brl_per_dc_kwh = wear_brl_per_dc_kwh
        self.version = 0
        self.committed = False
        self.ledger: list[LedgerEntry] = []
        self.swap_ledger = list(swap_ledger)
        self._fulfilled_reservation_ids = {entry.reservation_id for entry in swap_ledger}
        self._used_pack_ids = set(self.packs)
        self._used_pack_ids.update(
            pack_id for entry in swap_ledger
            for pack_id in (entry.delivered_pack_id, entry.returned_pack_id)
        )
        self._committed_preview: Preview | None = None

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
                        or pack.quarantined
                        or pack.id in assigned):
                    raise ValueError(f"invalid assignment for reservation {reservation.id}")
                assigned.add(pack.id)

    def _ensure_open(self) -> None:
        if self.committed:
            raise AlreadyCommitted("this step already has a ledger entry")

    @property
    def effective_site_export_kw(self) -> float:
        return 0.0 if self.telemetry_expired else self.site_export_kw

    def expire_telemetry(self) -> None:
        """Apply an explicit synthetic operator event; no age threshold is inferred."""
        self._ensure_open()
        if self.telemetry_expired:
            raise ValueError("telemetry is already marked expired")
        self.telemetry_expired = True
        self.version += 1

    def add_reservation(self, reservation: Reservation) -> None:
        """Bind the first free pack with enough energy or charge capacity."""
        self._ensure_open()
        if (reservation.id in self._fulfilled_reservation_ids
                or any(item.id == reservation.id for item in self.reservations)):
            raise ValueError(f"duplicate reservation ID: {reservation.id}")
        updated = [*self.reservations, reservation]
        self._validate_reservations(updated)
        assigned = {item.pack_id for item in updated if item.pack_id is not None}
        if reservation.pack_id is None:
            pack = next((p for p in self.packs.values()
                         if p.available and p.id not in assigned
                         and p.family == reservation.family
                         and (p.energy_kwh >= reservation.min_energy_kwh
                              or (p.max_charge_kw > 0 and p.max_energy_kwh is not None
                                  and p.max_energy_kwh >= reservation.min_energy_kwh))), None)
            if pack is not None:
                updated[-1] = replace(reservation, pack_id=pack.id)
        self.reservations = updated
        self.version += 1

    def withdraw_reservation(self, reservation_id: str) -> None:
        """Remove an active reservation from the planned state without changing swap history."""
        self._ensure_open()
        if not isinstance(reservation_id, str) or not reservation_id:
            raise ValueError("reservation ID must be a non-empty string")
        updated = [item for item in self.reservations if item.id != reservation_id]
        if len(updated) == len(self.reservations):
            raise ValueError("reservation is not active")
        self.reservations = updated
        self.version += 1

    def reduce_site_export_limit(self, site_export_kw: float) -> None:
        """Lower the synthetic site's export ceiling and invalidate prior previews."""
        self._ensure_open()
        if (isinstance(site_export_kw, bool)
                or not isinstance(site_export_kw, (int, float))
                or not math.isfinite(site_export_kw) or site_export_kw < 0):
            raise ValueError("site export limit must be a finite non-negative number")
        if site_export_kw > self.site_export_kw:
            raise ValueError("site export limit cannot increase")
        self.site_export_kw = float(site_export_kw)
        self.version += 1

    def set_pack_available(self, pack_id: str, available: bool) -> None:
        self._ensure_open()
        if type(available) is not bool:
            raise ValueError("available must be a boolean")
        if pack_id not in self.packs:
            raise ValueError(f"unknown pack: {pack_id}")
        if self.packs[pack_id].quarantined and available:
            raise ValueError("a quarantined pack requires inspection before release")
        self.packs[pack_id] = replace(self.packs[pack_id], available=available)
        self.version += 1

    def fulfill_swap(self, reservation_id: str, delivered_pack_id: str,
                     returned_pack_id: str, returned_energy_kwh: float) -> SwapLedgerEntry:
        self._ensure_open()
        reservation = next((item for item in self.reservations
                            if item.id == reservation_id), None)
        pack = self.packs.get(delivered_pack_id)
        if (reservation is None or reservation.pack_id != delivered_pack_id
                or pack is None or pack.family != reservation.family):
            raise ValueError("swap requires the reservation's assigned compatible pack")
        if not pack.available or pack.quarantined or pack.energy_kwh < reservation.min_energy_kwh:
            raise ValueError("delivered pack is unavailable or below the reservation energy")
        if (not isinstance(returned_pack_id, str) or not returned_pack_id
                or len(returned_pack_id) > 64 or returned_pack_id in self._used_pack_ids):
            raise ValueError("returned pack ID must be new and distinct")
        if (not isinstance(returned_energy_kwh, Real)
                or isinstance(returned_energy_kwh, bool)
                or not math.isfinite(returned_energy_kwh)
                or not 0 <= returned_energy_kwh <= 10):
            raise ValueError("returned pack energy must be finite and between 0 and 10 kWh")
        # shortcut: return capacity is unknown while quarantined, set it during an inspection release.
        returned_pack = Pack(
            returned_pack_id, reservation.family, float(returned_energy_kwh),
            0.0, 0.0, available=False, quarantined=True,
        )
        next_packs = self.packs.copy()
        del next_packs[delivered_pack_id]
        next_packs[returned_pack_id] = returned_pack
        if len(next_packs) > 24:
            raise ValueError("the run cannot contain more than 24 packs")
        next_reservations = [item for item in self.reservations
                             if item.id != reservation_id]
        entry = SwapLedgerEntry(
            self.version + 1, reservation.id, reservation.family,
            pack.id, pack.energy_kwh, returned_pack.id, returned_pack.energy_kwh,
        )
        self.packs = next_packs
        self.reservations = next_reservations
        self.swap_ledger.append(entry)
        self._fulfilled_reservation_ids.add(reservation.id)
        self._used_pack_ids.add(returned_pack_id)
        self.version += 1
        return entry

    def preview(self, *, charge: bool = False) -> Preview:
        if not isinstance(charge, bool):
            raise ValueError("charge must be a boolean")
        assigned = {item.pack_id for item in self.reservations if item.pack_id is not None}
        reserved_targets = {
            item.pack_id: item.min_energy_kwh
            for item in self.reservations
            if item.pack_id is not None
            and self.packs[item.pack_id].available
            and self.packs[item.pack_id].energy_kwh < item.min_energy_kwh
        }
        charge_mode = charge or bool(reserved_targets)
        charge_allocations: list[ChargeAllocation] = []
        allocations: list[Allocation] = []
        projected = {pack_id: pack.energy_kwh for pack_id, pack in self.packs.items()}

        if charge_mode:
            if charge:
                reserved_ids = [item.pack_id for item in self.reservations
                                if item.pack_id is not None]
                pack_ids = [*reserved_ids, *sorted(set(self.packs) - set(reserved_ids))]
            else:
                pack_ids = [item.pack_id for item in self.reservations
                            if item.pack_id in reserved_targets]
            site_kw_left = self.site_import_kw
            for pack_id in pack_ids:
                pack = self.packs[pack_id]
                if (not pack.available or pack.quarantined
                        or pack.max_energy_kwh is None or site_kw_left <= 0):
                    continue
                headroom = pack.max_energy_kwh - pack.energy_kwh
                target_dc = (headroom if charge else
                             min(headroom, reserved_targets[pack_id] - pack.energy_kwh))
                power_kw = min(pack.max_charge_kw, site_kw_left,
                               target_dc / (pack.eta_charge * self.step_hours))
                if power_kw <= 0:
                    continue
                import_kwh = power_kw * self.step_hours
                added_kwh = min(target_dc, import_kwh * pack.eta_charge)
                projected[pack_id] = min(pack.max_energy_kwh,
                                         pack.energy_kwh + added_kwh)
                added_kwh = projected[pack_id] - pack.energy_kwh
                charge_allocations.append(ChargeAllocation(
                    pack_id, power_kw, import_kwh, added_kwh, projected[pack_id]
                ))
                site_kw_left -= power_kw
        else:
            service_ready = all(
                item.pack_id is not None
                and self.packs[item.pack_id].available
                and not self.packs[item.pack_id].quarantined
                and self.packs[item.pack_id].energy_kwh >= item.min_energy_kwh
                for item in self.reservations
            )
            if service_ready:
                site_kw_left = self.effective_site_export_kw
                for pack in sorted(self.packs.values(), key=lambda item: item.id):
                    if (not pack.available or pack.quarantined
                            or pack.id in assigned or site_kw_left <= 0):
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
                    projected[pack.id] -= removed_kwh
                    allocations.append(Allocation(
                        pack.id, power_kw, export_kwh, removed_kwh, projected[pack.id]
                    ))
                    site_kw_left -= power_kw

        service_feasible = all(
            item.pack_id is not None
            and self.packs[item.pack_id].available
            and not self.packs[item.pack_id].quarantined
            and projected[item.pack_id] >= item.min_energy_kwh
            for item in self.reservations
        )
        import_kw = sum(item.power_kw for item in charge_allocations)
        imported = sum(item.import_kwh for item in charge_allocations)
        export_kw = sum(item.power_kw for item in allocations)
        exported = sum(item.export_kwh for item in allocations)
        wear_throughput = (
            sum(item.energy_added_kwh for item in charge_allocations)
            + sum(item.energy_removed_kwh for item in allocations)
        )
        margin = (exported * (self.sell_price_brl_per_kwh - self.export_fee_brl_per_kwh)
                  - imported * self.buy_price_brl_per_kwh
                  - wear_throughput * self.wear_brl_per_dc_kwh)
        mode = "charge" if charge_mode else ("export" if service_feasible else "hold")
        return Preview(self.version, mode, charge, tuple(allocations), tuple(charge_allocations),
                       import_kw, imported, export_kw, exported, margin, service_feasible)

    def commit(self, preview: Preview, *, planned: bool = False) -> LedgerEntry:
        if not isinstance(preview, Preview):
            raise InvalidPreview("expected a preview from this simulation")
        if self.committed:
            if preview == self._committed_preview:
                return self.ledger[0]
            raise AlreadyCommitted("this step already has a different ledger entry")
        if preview.version != self.version:
            raise StalePreview("state changed after this preview")
        if not planned and preview != self.preview(charge=preview.requested_charge):
            raise InvalidPreview("preview does not match the current validated dispatch")
        if type(preview.requested_charge) is not bool:
            raise InvalidPreview("charge request must be a boolean")
        if (preview.import_kw < -1e-12 or preview.export_kw < -1e-12
                or preview.import_kwh < -1e-12 or preview.export_kwh < -1e-12
                or preview.import_kw > self.site_import_kw + 1e-12
                or preview.export_kw > self.effective_site_export_kw + 1e-12):
            raise InvalidPreview("site power limit exceeded")
        if preview.import_kwh > 1e-12 and preview.export_kwh > 1e-12:
            raise InvalidPreview("site cannot import and export in the same step")
        if ({item.pack_id for item in preview.charge_allocations}
                & {item.pack_id for item in preview.allocations}):
            raise InvalidPreview("a pack cannot charge and discharge in the same step")
        if planned:
            charge_ids = [item.pack_id for item in preview.charge_allocations]
            export_ids = [item.pack_id for item in preview.allocations]
            if (len(set(charge_ids)) != len(charge_ids)
                    or len(set(export_ids)) != len(export_ids)):
                raise InvalidPreview("a planned action may include each pack only once")
            if set(export_ids) & {item.pack_id for item in self.reservations
                                  if item.pack_id is not None}:
                raise InvalidPreview("a reserved pack cannot export")
            if (not math.isclose(preview.import_kw, sum(item.power_kw for item in preview.charge_allocations))
                    or not math.isclose(preview.import_kwh, sum(item.import_kwh for item in preview.charge_allocations))
                    or not math.isclose(preview.export_kw, sum(item.power_kw for item in preview.allocations))
                    or not math.isclose(preview.export_kwh, sum(item.export_kwh for item in preview.allocations))):
                raise InvalidPreview("planned site totals do not match pack allocations")

        projected = {pack_id: pack.energy_kwh for pack_id, pack in self.packs.items()}
        for item in preview.charge_allocations:
            pack = self.packs.get(item.pack_id)
            if (pack is None or not pack.available
                    or item.power_kw < -1e-12 or item.import_kwh < -1e-12
                    or item.energy_added_kwh < -1e-12
                    or item.power_kw > pack.max_charge_kw + 1e-12
                    or pack.max_energy_kwh is None
                    or item.energy_after_kwh < pack.energy_kwh - 1e-12
                    or item.energy_after_kwh < pack.min_residual_kwh - 1e-12
                    or item.energy_after_kwh > pack.max_energy_kwh + 1e-12
                    or not math.isclose(item.import_kwh, item.power_kw * self.step_hours)
                    or not math.isclose(item.energy_added_kwh,
                                        item.import_kwh * pack.eta_charge)
                    or not math.isclose(item.energy_after_kwh,
                                        pack.energy_kwh + item.energy_added_kwh)):
                raise InvalidPreview(f"physical limit exceeded for pack {item.pack_id}")
            projected[item.pack_id] = item.energy_after_kwh
        for item in preview.allocations:
            pack = self.packs.get(item.pack_id)
            if (pack is None or not pack.available
                    or item.power_kw < -1e-12 or item.export_kwh < -1e-12
                    or item.energy_removed_kwh < -1e-12
                    or item.power_kw > pack.max_export_kw + 1e-12
                    or item.energy_after_kwh > pack.energy_kwh + 1e-12
                    or item.energy_after_kwh < pack.min_residual_kwh - 1e-12
                    or not math.isclose(item.export_kwh, item.power_kw * self.step_hours)
                    or not math.isclose(item.energy_removed_kwh,
                                        item.export_kwh / pack.eta_discharge)
                    or not math.isclose(item.energy_after_kwh,
                                        pack.energy_kwh - item.energy_removed_kwh)):
                raise InvalidPreview(f"physical limit exceeded for pack {item.pack_id}")
            projected[item.pack_id] = item.energy_after_kwh

        if planned:
            service_feasible = all(
                item.pack_id is not None
                and self.packs[item.pack_id].available
                and not self.packs[item.pack_id].quarantined
                and projected[item.pack_id] >= item.min_energy_kwh
                for item in self.reservations
            )
            wear = self.wear_brl_per_dc_kwh * (
                sum(item.energy_added_kwh for item in preview.charge_allocations)
                + sum(item.energy_removed_kwh for item in preview.allocations)
            )
            margin = (preview.export_kwh * (self.sell_price_brl_per_kwh - self.export_fee_brl_per_kwh)
                      - preview.import_kwh * self.buy_price_brl_per_kwh - wear)
            expected_mode = ("charge" if preview.import_kw > 1e-12 else
                             "export" if preview.export_kw > 1e-12 else "hold")
            if (preview.mode != expected_mode
                    or preview.service_feasible != service_feasible
                    or not math.isclose(preview.margin_brl, margin)):
                raise InvalidPreview("planned service or accounting does not match the simulation")

        entry = LedgerEntry(preview.version, preview.mode, preview.allocations,
                            preview.charge_allocations, preview.import_kw,
                            preview.import_kwh, preview.export_kw, preview.export_kwh,
                            preview.margin_brl, preview.service_feasible)
        for item in preview.charge_allocations:
            self.packs[item.pack_id] = replace(
                self.packs[item.pack_id], energy_kwh=item.energy_after_kwh
            )
        for item in preview.allocations:
            self.packs[item.pack_id] = replace(
                self.packs[item.pack_id], energy_kwh=item.energy_after_kwh
            )
        self.ledger.append(entry)
        self._committed_preview = preview
        self.committed = True
        self.version += 1
        return entry
