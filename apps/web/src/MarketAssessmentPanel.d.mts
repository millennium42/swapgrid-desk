import type { ReactNode } from 'react'
import type { MarketAssessment } from './types'

export declare function MarketAssessmentPanel(props: {
  assessment: MarketAssessment | null
  currentVersion: number
  onRequest: () => void
  busy: boolean
  disabled: boolean
}): ReactNode
