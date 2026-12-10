import type { ReactNode } from 'react'
import type { ServiceAssessment } from './types'

export declare function ServiceAssessmentPanel(props: {
  assessment: ServiceAssessment | null
  currentVersion: number
  onRequest: () => void
  busy: boolean
  disabled: boolean
}): ReactNode
