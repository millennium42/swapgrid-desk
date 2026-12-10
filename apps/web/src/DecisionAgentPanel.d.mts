import type { DecisionAgentResponse, MpcCandidate } from './types'

export interface DecisionAgentPanelProps {
  decision: DecisionAgentResponse | null
  decisionRunId: string | null
  currentRunId: string | null
  currentVersion: number | null
  candidate: MpcCandidate | null
  staleNotice?: boolean
}

export declare function DecisionAgentPanel(props: DecisionAgentPanelProps): import('react').ReactElement

export declare function isValidDecision(
  decision: DecisionAgentResponse | null,
  decisionRunId: string | null,
  currentRunId: string | null,
  currentVersion: number,
  candidate: MpcCandidate | null,
): boolean
