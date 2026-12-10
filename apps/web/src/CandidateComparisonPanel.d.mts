import type { DecisionAgentResponse, MpcCandidateSet } from './types'

export function CandidateComparisonPanel(props: {
  candidateSet: MpcCandidateSet | null
  decision: DecisionAgentResponse | null
  decisionRunId: string | null
  currentRunId: string
  currentVersion: number
  stale?: boolean
}): import('react').ReactElement | null
