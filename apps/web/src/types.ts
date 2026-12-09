export interface Scenario {
  id: string
  version: string
  summary: string
  pack_count: number
  max_events_per_run: number
}

export interface Pack {
  id: string
  family: string
  energy_kwh: number
  min_residual_kwh: number
  max_export_kw: number
  eta_discharge: number
  available: boolean
  max_charge_kw: number
  eta_charge: number
  max_energy_kwh: number | null
}

export interface Reservation {
  id: string
  family: string
  due_at: string
  min_energy_kwh: number
  pack_id: string | null
}

export interface LedgerEntry {
  version: number
  mode: 'charge' | 'export' | 'hold'
  allocations: { pack_id: string; power_kw: number; export_kwh: number; energy_removed_kwh: number; energy_after_kwh: number }[]
  charge_allocations: { pack_id: string; power_kw: number; import_kwh: number; energy_added_kwh: number; energy_after_kwh: number }[]
  import_kw: number
  import_kwh: number
  export_kw: number
  export_kwh: number
  margin_brl: number
  service_feasible: boolean
}

export interface RunSnapshot {
  run_id: string
  scenario_id: string
  scenario_version: string
  created_at: string
  mode: 'baseline'
  status: 'open' | 'committed'
  snapshot_version: number
  step_hours: number
  packs: Pack[]
  reservations: Reservation[]
  ledger: LedgerEntry[]
  metrics: { import_kwh: number; export_kwh: number; margin_brl: number }
}

export interface TraceEvent {
  seq: number
  type: string
  snapshot_version: number
  at: string
  details: Record<string, unknown>
}

export interface Report extends RunSnapshot {
  strategy: string
  units: { energy: string; power: string; margin: string }
  trace_id: string
  trace: TraceEvent[]
}
