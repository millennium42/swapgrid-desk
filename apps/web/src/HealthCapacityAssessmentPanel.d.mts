import type { ReactNode } from 'react'
import type { HealthCapacityAssessment } from './types'

export declare function HealthCapacityAssessmentPanel(props: {
  assessment: HealthCapacityAssessment | null
  assessmentRunId: string | null
  currentRunId: string | null
  currentVersion: number
  onRequest: () => void
  busy: boolean
  disabled: boolean
}): ReactNode
