import type { DecisionAgentResponse, MpcCandidateSet } from './types'

export function isValidCandidateSet(candidateSet: MpcCandidateSet | null, currentVersion?: number): boolean

export function isValidDecision(
  decision: DecisionAgentResponse | null,
  decisionRunId: string | null,
  currentRunId: string,
  currentVersion: number,
  candidateSet: MpcCandidateSet | null,
): boolean

export function DecisionAgentPanel(props: {
  decision: DecisionAgentResponse | null
  decisionRunId: string | null
  currentRunId: string
  currentVersion: number
  candidateSet: MpcCandidateSet | null
  staleNotice?: boolean
}): import('react').ReactElement
