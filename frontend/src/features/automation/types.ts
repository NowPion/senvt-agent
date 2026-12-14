import type { EnvironmentType } from '../../shared/types';
import type { InspectionThresholds } from '../inspections/types';

export interface InspectionPlan {
  summary: string;
  thresholds: InspectionThresholds;
  targets: { id: string; name: string; identifier: string; kind: 'app' | 'host'; env: EnvironmentType }[];
}

export type ReviewKind = 'incident' | 'inspection';

export interface ReviewIndex {
  id: string;
  title: string;
  summary: string;
  state: string;
  kind: ReviewKind;
  source_id: string;
  created_at: string;
}

export interface AutomationReview extends ReviewIndex {
  analysis: string;
  next_steps: string[];
  unknowns: string[];
  evidence_ids: number[];
  evidence: { at: string | null; text: string }[];
}

export interface DailyScope {
  day: string;
  timezone: string;
}

export interface DailyFacts extends DailyScope {
  as_of: string;
  totals: Record<string, number>;
  gaps: string[];
  evidence: AutomationReview['evidence'];
}

export interface DailyIndex extends DailyScope {
  id: string;
  created_at: string;
}

export interface DailyReport extends DailyIndex {
  facts: DailyFacts;
  result: Pick<AutomationReview, 'summary' | 'analysis' | 'next_steps' | 'unknowns' | 'evidence_ids'>;
}
