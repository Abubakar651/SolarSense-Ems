'use client';

import { Icon } from '@/components/ui/icon';
import type { VisionFrameVerdict } from '../actions';

export const CONDITION_LABELS: Record<string, string> = {
  clean: 'Clean',
  dusty: 'Dusty',
  bird_drop: 'Bird droppings',
  electrical_damage: 'Electrical damage',
  physical_damage: 'Physical damage',
};

const ALL_CLASSES = ['clean', 'dusty', 'bird_drop', 'electrical_damage', 'physical_damage'] as const;

export type ScanState =
  | { status: 'scanning'; verdict: VisionFrameVerdict | null }
  | { status: 'ready'; verdict: VisionFrameVerdict }
  | { status: 'demo' }
  | { status: 'error'; message: string; verdict: VisionFrameVerdict | null };

export function conditionTone(severity?: string, condition?: string): 'ok' | 'warn' | 'bad' | 'info' {
  if (severity === 'NONE') return 'ok';
  if (severity === 'LOW') return 'info';
  if (severity === 'MEDIUM') return 'warn';
  if (severity === 'HIGH' || severity === 'CRITICAL' || severity === 'EMERGENCY') return 'bad';
  if (condition === 'clean') return 'ok';
  if (condition === 'dusty') return 'warn';
  return 'bad';
}

interface PanelVisionDiagnosticsProps {
  scan: ScanState;
  frameTime: string;
  useTta: boolean;
}

/** Displays stabilized EMA probabilities, calibrated soiling tier, electrical PR fusion, and daily loss metrics. */
export function PanelVisionDiagnostics({ scan, frameTime, useTta }: PanelVisionDiagnosticsProps) {
  const verdict = 'verdict' in scan ? scan.verdict : null;
  const sortedProbs = verdict
    ? [...ALL_CLASSES].sort(
        (a, b) => (verdict.allProbabilities[b] ?? 0) - (verdict.allProbabilities[a] ?? 0),
      )
    : [];

  const metaParts = verdict
    ? [
        `Frame ${frameTime}`,
        useTta ? '2-pass TTA' : 'Single pass',
        verdict.maskApplied ? 'Masked' : verdict.roiApplied ? 'ROI' : null,
        verdict.emaFrames && verdict.emaFrames > 1 ? `EMA ×${verdict.emaFrames}` : null,
        `${verdict.inferenceTimeMs.toFixed(0)} ms`,
      ].filter(Boolean)
    : [];

  const headline = verdict
    ? verdict.isOod
      ? 'Uncertain / OOD frame'
      : verdict.tierLabel
        ? verdict.tierLabel
        : `${CONDITION_LABELS[verdict.condition] ?? verdict.condition} (${(verdict.confidence * 100).toFixed(1)}%)`
    : '';

  return (
    <div className="cctv-diag" aria-live="polite">
      {scan.status === 'error' && (
        <div className="badge b-bad" role="alert" style={{ justifySelf: 'start' }}>
          <Icon name="alert" />
          <span>{scan.message}</span>
        </div>
      )}

      {scan.status === 'demo' && (
        <p className="small muted">
          Sample mode is active: the live PyTorch EfficientNet-B2 classifier is disabled in mocks.
        </p>
      )}

      {scan.status === 'scanning' && verdict === null && (
        <div className="cctv-verdict">
          <p className="small muted">
            Decoding video frame and running EfficientNet-B2 optical inspection…
          </p>
        </div>
      )}

      {verdict && (
        <>
          <div className="cctv-verdict">
            <div className="cctv-verdict-top">
              <div>
                <div className="xs muted">{metaParts.join(' · ')}</div>
                <div style={{ fontSize: '1.125rem', fontWeight: 600, marginTop: 2 }}>
                  {headline}
                </div>
              </div>
              <span className={`badge b-${verdict.isOod ? 'warn' : conditionTone(verdict.severity, verdict.condition)}`}>
                {verdict.isOod ? 'Needs review' : `Severity: ${verdict.severity}`}
              </span>
            </div>
            <div className="cctv-fusion-row">
              {verdict.fusionMode === 'visual_plus_pr' && verdict.electricalPrLossPct != null ? (
                <span className="badge b-info">{`Electrical PR: -${verdict.electricalPrLossPct.toFixed(1)}%`}</span>
              ) : (
                <span className="badge b-neutral">Visual-only</span>
              )}
              {verdict.maskApplied && (
                <span className="badge b-neutral">Corridor masked</span>
              )}
            </div>
            <p className="small muted" style={{ marginTop: 8 }}>
              {verdict.recommendedAction}
            </p>
          </div>

          <div className="cctv-probs" aria-label="EfficientNet-B2 class probabilities">
            {sortedProbs.map((cls) => {
              const pct = Math.max(0, Math.min(100, (verdict.allProbabilities[cls] ?? 0) * 100));
              return (
                <div key={cls} className="cctv-prob-row">
                  <div className="cctv-prob-head">
                    <span>{CONDITION_LABELS[cls] ?? cls}</span>
                    <span className="num muted">{`${pct.toFixed(1)}%`}</span>
                  </div>
                  <div className="bar">
                    <i style={{ width: `${pct.toFixed(1)}%` }} />
                  </div>
                </div>
              );
            })}
          </div>

          <div className="cctv-metrics">
            <div className="cctv-metric">
              <div className="cctv-metric-lbl">Est. PR derate</div>
              <div className="cctv-metric-val num">{`${(verdict.estimatedDeratePr * 100).toFixed(0)}%`}</div>
            </div>
            <div className="cctv-metric">
              <div className="cctv-metric-lbl">Daily loss</div>
              <div className="cctv-metric-val num">{`${verdict.estimatedDailyKwhLost.toFixed(2)} kWh`}</div>
            </div>
            <div className="cctv-metric">
              <div className="cctv-metric-lbl">Daily impact</div>
              <div className="cctv-metric-val num">{`PKR ${verdict.estimatedDailyPkrLost.toFixed(0)}`}</div>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
