import { memo } from 'react';
import type { PlanLayout } from '@/lib/charts/plan-layout';
import { smooth, smoothArea, type Point } from '@/lib/charts/smooth';
import { pad } from '@/lib/format';
import { FadeGradient } from './gradient';

export interface PlanSeries {
  solar: number[];
  load: number[];
  soc: number[];
  peakStartHour: number;
  peakEndHour: number;
}

export interface PlanActualSeries {
  solar: (number | null)[];
  load: (number | null)[];
  soc: (number | null)[];
  grid?: (number | null)[];
}

/** Raw un-averaged intraday actual reading (5-min cadence + exact 1-min peaks & latest Now). */
export interface PlanIntradayPoint {
  time: string;
  minuteOfDay: number;
  solarKw: number;
  loadKw: number;
  gridImportKw: number;
  socPct: number | null;
}

export interface MergedPlanSeries {
  solar: number[];
  load: number[];
  soc: number[];
  grid: number[];
  isActual: boolean[];
  hasActuals: boolean;
  lastActualHour: number;
}

/**
 * Merges logged hourly actuals (for `hour <= nowHour`) onto the 24-hour forecast series.
 * Future hours and missing actuals fall back cleanly to the plan series.
 */
export function mergePlanWithActuals(
  series: PlanSeries & { grid: number[] },
  actuals: PlanActualSeries | null | undefined,
  nowHour: number,
): MergedPlanSeries {
  const len = series.solar.length;
  const solar: number[] = [];
  const load: number[] = [];
  const soc: number[] = [];
  const grid: number[] = [];
  const isActual: boolean[] = [];
  let lastActualHour = -1;

  for (let h = 0; h < len; h++) {
    const aSolar = h <= nowHour ? actuals?.solar[h] : null;
    const aLoad = h <= nowHour ? actuals?.load[h] : null;
    const aSoc = h <= nowHour ? actuals?.soc[h] : null;
    const aGrid = h <= nowHour ? actuals?.grid?.[h] : null;
    const hasHourActual = aSolar != null && aLoad != null;

    solar.push(hasHourActual ? aSolar : (series.solar[h] as number));
    load.push(hasHourActual ? aLoad : (series.load[h] as number));
    soc.push(aSoc != null && h <= nowHour ? aSoc : (series.soc[h] as number));
    grid.push(aGrid != null && h <= nowHour ? aGrid : (series.grid[h] as number));
    isActual.push(hasHourActual);
    if (hasHourActual) lastActualHour = h;
  }

  return {
    solar,
    load,
    soc,
    grid,
    isActual,
    hasActuals: lastActualHour >= 0,
    lastActualHour,
  };
}

function polylinePath(points: readonly Point[]): string {
  if (points.length === 0) return '';
  return points
    .map(([px, py], idx) => `${idx === 0 ? 'M' : 'L'}${px.toFixed(1)},${py.toFixed(1)}`)
    .join(' ');
}

function polylineArea(points: readonly Point[], baselineY: number): string {
  if (points.length === 0) return '';
  const first = points[0]!;
  const last = points[points.length - 1]!;
  return `${polylinePath(points)} L${last[0].toFixed(1)},${baselineY.toFixed(1)} L${first[0].toFixed(1)},${baselineY.toFixed(1)}Z`;
}

/** Splits an array of nullable values into contiguous linear SVG segments (gaps on null). */
function nullablePolylineSegments(points: readonly (Point | null)[]): string[] {
  const segs: string[] = [];
  let cur: Point[] = [];
  for (const pt of points) {
    if (pt === null) {
      if (cur.length >= 2) segs.push(polylinePath(cur));
      cur = [];
      continue;
    }
    cur.push(pt);
  }
  if (cur.length >= 2) segs.push(polylinePath(cur));
  return segs;
}

function splitActualAndPlanSegments(
  points: Point[],
  isActual: boolean[],
): { actualPaths: string[]; planPaths: string[] } {
  const actualPaths: string[] = [];
  const planPaths: string[] = [];
  const n = points.length;
  if (n === 0) return { actualPaths, planPaths };

  let i = 0;
  while (i < n) {
    const kind = Boolean(isActual[i]);
    let j = i;
    while (j + 1 < n && Boolean(isActual[j + 1]) === kind) j++;
    const start = !kind && i > 0 ? i - 1 : i;
    const slice = points.slice(start, j + 1);
    if (slice.length >= 2) {
      const path = smooth(slice);
      if (kind) actualPaths.push(path);
      else planPaths.push(path);
    }
    i = j + 1;
  }
  return { actualPaths, planPaths };
}

interface StaticProps {
  id: string;
  w: number;
  h: number;
  layout: PlanLayout;
  series: PlanSeries;
  merged?: MergedPlanSeries;
  intraday?: readonly PlanIntradayPoint[] | null;
  /** Hidden when it would collide with the "Now" label. */
  showPeakLabel: boolean;
}

/**
 * Everything in the plan chart that does not depend on the pointer. Memoised so scrubbing
 * stays fast without re-creating the plotted SVG curves.
 */
export const PlanChartStatic = memo(function PlanChartStatic({
  id,
  w,
  h,
  layout,
  series,
  merged,
  intraday = null,
  showPeakLabel,
}: StaticProps) {
  const { m, iw, batteryTop, batteryBottom, x, hourEdge, nowX, ySolar, yBattery, tickEvery } = layout;
  const { peakStartHour, peakEndHour } = series;
  const ticks = Array.from({ length: Math.ceil(24 / tickEvery) }, (_, k) => k * tickEvery);
  const useIntraday = intraday !== null && intraday.length > 0;

  if (useIntraday) {
    const px = (p: PlanIntradayPoint) => nowX(Math.floor(p.minuteOfDay / 60), p.minuteOfDay % 60);
    const actSolarPts: Point[] = intraday.map((p) => [px(p), ySolar(p.solarKw)]);
    const actLoadPts: Point[] = intraday.map((p) => [px(p), ySolar(p.loadKw)]);
    const actSocPts: (Point | null)[] = intraday.map((p) =>
      p.socPct === null ? null : [px(p), yBattery(p.socPct)],
    );
    const actSocDefined: Point[] = actSocPts.filter((p): p is Point => p !== null);
    const actBatSegs = nullablePolylineSegments(actSocPts);

    const lastPt = intraday[intraday.length - 1]!;
    const lastHour = Math.floor(lastPt.minuteOfDay / 60);
    const lastX = px(lastPt);
    const lastSoc =
      [...intraday].reverse().find((p) => p.socPct !== null)?.socPct ?? (series.soc[lastHour] as number);

    const futureHours: number[] = [];
    for (let hr = lastHour + 1; hr < series.solar.length; hr++) futureHours.push(hr);

    const planSolarPts: Point[] =
      futureHours.length > 0
        ? [[lastX, ySolar(lastPt.solarKw)], ...futureHours.map((hr): Point => [x(hr), ySolar(series.solar[hr] as number)])]
        : [];
    const planLoadPts: Point[] =
      futureHours.length > 0
        ? [[lastX, ySolar(lastPt.loadKw)], ...futureHours.map((hr): Point => [x(hr), ySolar(series.load[hr] as number)])]
        : [];
    const planBatPts: Point[] =
      futureHours.length > 0
        ? [[lastX, yBattery(lastSoc)], ...futureHours.map((hr): Point => [x(hr), yBattery(series.soc[hr] as number)])]
        : [];

    // Dynamic peak dot: compare raw un-averaged intraday PV peak against future forecast peak.
    let bestAct = intraday[0]!;
    for (const p of intraday) {
      if (p.solarKw > bestAct.solarKw) bestAct = p;
    }
    let bestFutHour = -1;
    let bestFutKw = -1;
    for (const hr of futureHours) {
      const kw = series.solar[hr] as number;
      if (kw > bestFutKw) {
        bestFutKw = kw;
        bestFutHour = hr;
      }
    }
    const peakIsActual = bestAct.solarKw >= bestFutKw;
    const peakDotX = peakIsActual ? px(bestAct) : x(bestFutHour);
    const peakDotKw = peakIsActual ? bestAct.solarKw : bestFutKw;
    const peakDotY = ySolar(peakDotKw);
    const peakLabelText = peakIsActual ? `${peakDotKw.toFixed(2)} kW` : `${peakDotKw.toFixed(1)} kW`;

    return (
      <>
        <defs>
          <FadeGradient id={`${id}-gs`} color="var(--c-solar)" />
          <FadeGradient id={`${id}-gb`} />
          <clipPath id={`${id}-cu-act`}>
            <path d={polylineArea(actLoadPts, ySolar(0))} />
          </clipPath>
          {planLoadPts.length >= 2 && (
            <clipPath id={`${id}-cu-fut`}>
              <path d={smoothArea(planLoadPts, ySolar(0))} />
            </clipPath>
          )}
        </defs>
        <rect
          x={hourEdge(peakStartHour)}
          y={m.t}
          width={(iw * (peakEndHour - peakStartHour)) / 24}
          height={batteryBottom - m.t}
          fill="var(--tint)"
          data-peak-band="true"
        />
        <text
          x={hourEdge((peakStartHour + peakEndHour) / 2)}
          y={m.t + 12}
          textAnchor="middle"
          className="em pri"
        >
          Peak
        </text>
        {[...layout.solarTicks].map((v) => (
          <g key={`kw-${v}`}>
            <line className="gridline" x1={m.l} x2={w - m.r} y1={ySolar(v)} y2={ySolar(v)} />
            <text x={m.l - 8} y={ySolar(v) + 4} textAnchor="end">
              {`${v}${v === layout.solarMax ? ' kW' : ''}`}
            </text>
          </g>
        ))}
        {[0, 50, 100].map((v) => (
          <g key={`pct-${v}`}>
            <line className="gridline" x1={m.l} x2={w - m.r} y1={yBattery(v)} y2={yBattery(v)} />
            <text x={m.l - 8} y={yBattery(v) + 4} textAnchor="end">
              {`${v}%`}
            </text>
          </g>
        ))}
        <text x={m.l} y={batteryTop - 8} className="lbl">
          Battery
        </text>
        {ticks.map((hour) => (
          <text key={hour} x={hourEdge(hour)} y={h - 5} textAnchor="middle">
            {`${pad(hour)}:00`}
          </text>
        ))}

        {/* Actual linear solar area + self-consumed overlap (zero spline overshoot) */}
        {actSolarPts.length >= 2 && (
          <>
            <path d={polylineArea(actSolarPts, ySolar(0))} className="fade" fill={`url(#${id}-gs)`} />
            <path
              className="fade"
              d={polylineArea(actSolarPts, ySolar(0))}
              fill="var(--c-solar)"
              opacity=".34"
              clipPath={`url(#${id}-cu-act)`}
            />
          </>
        )}
        {planSolarPts.length >= 2 && (
          <>
            <path
              d={smoothArea(planSolarPts, ySolar(0))}
              className="fade"
              fill={`url(#${id}-gs)`}
              opacity=".55"
            />
            <path
              className="fade"
              d={smoothArea(planSolarPts, ySolar(0))}
              fill="var(--c-solar)"
              opacity=".22"
              clipPath={`url(#${id}-cu-fut)`}
            />
          </>
        )}

        {/* Solar curves: crisp solid linear actual + dashed forecast plan */}
        {actSolarPts.length >= 2 && (
          <path
            d={polylinePath(actSolarPts)}
            fill="none"
            stroke="var(--c-solar)"
            strokeWidth="2"
            strokeLinejoin="round"
            strokeLinecap="round"
            data-series="solar-actual"
          />
        )}
        {planSolarPts.length >= 2 && (
          <path
            d={smooth(planSolarPts)}
            fill="none"
            stroke="var(--c-solar)"
            strokeWidth="1.9"
            strokeDasharray="5 4"
            strokeLinecap="round"
            opacity=".85"
            data-series="solar-plan"
          />
        )}

        {/* Dynamic peak PV marker matching SEMS+ 1-min peak */}
        {peakDotKw > 0 && (
          <>
            <circle
              cx={peakDotX}
              cy={peakDotY}
              r="3.5"
              fill="#fff"
              stroke="var(--c-solar)"
              strokeWidth="2"
              data-peak-dot="true"
            />
            {showPeakLabel && (
              <text
                x={peakDotX}
                y={Math.max(m.t + 12, peakDotY - 10)}
                textAnchor="middle"
                className="em"
                data-peak-label="true"
              >
                {peakLabelText}
              </text>
            )}
          </>
        )}

        {/* Home load: crisp solid linear actual + dashed forecast plan */}
        {actLoadPts.length >= 2 && (
          <>
            <path
              d={polylinePath(actLoadPts)}
              className="halo"
              fill="none"
              strokeWidth="4.2"
              strokeLinejoin="round"
              strokeLinecap="round"
              opacity=".85"
            />
            <path
              d={polylinePath(actLoadPts)}
              fill="none"
              stroke="var(--text)"
              strokeWidth="1.8"
              strokeLinejoin="round"
              strokeLinecap="round"
              data-series="load-actual"
            />
          </>
        )}
        {planLoadPts.length >= 2 && (
          <path
            d={smooth(planLoadPts)}
            fill="none"
            stroke="var(--text)"
            strokeWidth="1.9"
            strokeDasharray="5 4"
            strokeLinejoin="round"
            strokeLinecap="round"
            opacity=".8"
            data-series="load-plan"
          />
        )}

        {/* Battery SoC: crisp solid linear actual + dashed forecast plan */}
        {actSocDefined.length >= 2 && (
          <path
            d={polylineArea(actSocDefined, yBattery(0))}
            className="fade"
            fill={`url(#${id}-gb)`}
          />
        )}
        {planBatPts.length >= 2 && (
          <path
            d={smoothArea(planBatPts, yBattery(0))}
            className="fade"
            fill={`url(#${id}-gb)`}
            opacity=".55"
          />
        )}
        {actBatSegs.map((d, idx) => (
          <path
            key={`ba-${idx}`}
            d={d}
            fill="none"
            stroke="var(--primary)"
            strokeWidth="2"
            strokeLinejoin="round"
            strokeLinecap="round"
            data-series="battery-actual"
          />
        ))}
        {planBatPts.length >= 2 && (
          <path
            d={smooth(planBatPts)}
            fill="none"
            stroke="var(--primary)"
            strokeWidth="1.9"
            strokeDasharray="5 4"
            strokeLinecap="round"
            opacity=".8"
            data-series="battery-plan"
          />
        )}
      </>
    );
  }

  // Hourly fallback path (used by /plan, landing hero, and callers without intraday points).
  const solar = merged?.solar ?? series.solar;
  const load = merged?.load ?? series.load;
  const soc = merged?.soc ?? series.soc;
  const hasActuals = Boolean(merged?.hasActuals);
  const isActual = merged?.isActual ?? [];
  const lastActualHour = merged?.lastActualHour ?? -1;

  const solarPoints: Point[] = solar.map((v, i) => [x(i), ySolar(v)]);
  const loadPoints: Point[] = load.map((v, i) => [x(i), ySolar(v)]);
  const batteryPoints: Point[] = soc.map((v, i) => [x(i), yBattery(v)]);
  const peakIndex = solar.indexOf(Math.max(...solar));
  const peakKw = solar[peakIndex] as number;

  const solarSegs = hasActuals ? splitActualAndPlanSegments(solarPoints, isActual) : null;
  const loadSegs = hasActuals ? splitActualAndPlanSegments(loadPoints, isActual) : null;
  const socActualFlags = hasActuals ? isActual.map((ok, i) => ok && merged?.soc[i] != null) : [];
  const batSegs = hasActuals ? splitActualAndPlanSegments(batteryPoints, socActualFlags) : null;

  const splitX = lastActualHour >= 0 ? x(lastActualHour) : w - m.r;
  const solarAreaPath = smoothArea(solarPoints, ySolar(0));
  const batteryAreaPath = smoothArea(batteryPoints, yBattery(0));

  return (
    <>
      <defs>
        <FadeGradient id={`${id}-gs`} color="var(--c-solar)" />
        <FadeGradient id={`${id}-gb`} />
        <clipPath id={`${id}-cu`}>
          <path d={smoothArea(loadPoints, ySolar(0))} />
        </clipPath>
        {hasActuals && (
          <>
            <clipPath id={`${id}-past`}>
              <rect x={m.l} y={m.t} width={Math.max(0, splitX - m.l)} height={batteryBottom - m.t} />
            </clipPath>
            <clipPath id={`${id}-future`}>
              <rect x={splitX} y={m.t} width={Math.max(0, w - m.r - splitX)} height={batteryBottom - m.t} />
            </clipPath>
          </>
        )}
      </defs>
      <rect
        x={hourEdge(peakStartHour)}
        y={m.t}
        width={(iw * (peakEndHour - peakStartHour)) / 24}
        height={batteryBottom - m.t}
        fill="var(--tint)"
        data-peak-band="true"
      />
      <text
        x={hourEdge((peakStartHour + peakEndHour) / 2)}
        y={m.t + 12}
        textAnchor="middle"
        className="em pri"
      >
        Peak
      </text>
      {[...layout.solarTicks].map((v) => (
        <g key={`kw-${v}`}>
          <line className="gridline" x1={m.l} x2={w - m.r} y1={ySolar(v)} y2={ySolar(v)} />
          <text x={m.l - 8} y={ySolar(v) + 4} textAnchor="end">
            {`${v}${v === layout.solarMax ? ' kW' : ''}`}
          </text>
        </g>
      ))}
      {[0, 50, 100].map((v) => (
        <g key={`pct-${v}`}>
          <line className="gridline" x1={m.l} x2={w - m.r} y1={yBattery(v)} y2={yBattery(v)} />
          <text x={m.l - 8} y={yBattery(v) + 4} textAnchor="end">
            {`${v}%`}
          </text>
        </g>
      ))}
      <text x={m.l} y={batteryTop - 8} className="lbl">
        Battery
      </text>
      {ticks.map((hour) => (
        <text key={hour} x={hourEdge(hour)} y={h - 5} textAnchor="middle">
          {`${pad(hour)}:00`}
        </text>
      ))}

      {/* Solar area + self-consumed overlap */}
      {hasActuals ? (
        <>
          <path d={solarAreaPath} className="fade" fill={`url(#${id}-gs)`} clipPath={`url(#${id}-past)`} />
          <path
            d={solarAreaPath}
            className="fade"
            fill={`url(#${id}-gs)`}
            opacity=".55"
            clipPath={`url(#${id}-future)`}
          />
          <path
            className="fade"
            d={solarAreaPath}
            fill="var(--c-solar)"
            opacity=".34"
            clipPath={`url(#${id}-cu)`}
          />
        </>
      ) : (
        <>
          <path d={solarAreaPath} className="fade" fill={`url(#${id}-gs)`} />
          <path
            className="fade"
            d={solarAreaPath}
            fill="var(--c-solar)"
            opacity=".30"
            clipPath={`url(#${id}-cu)`}
          />
        </>
      )}

      {/* Solar curve (solid actual vs dashed plan) */}
      {solarSegs ? (
        <>
          {solarSegs.actualPaths.map((d, idx) => (
            <path
              key={`sa-${idx}`}
              d={d}
              fill="none"
              stroke="var(--c-solar)"
              strokeWidth="2.2"
              strokeLinecap="round"
              data-series="solar-actual"
            />
          ))}
          {solarSegs.planPaths.map((d, idx) => (
            <path
              key={`sp-${idx}`}
              d={d}
              fill="none"
              stroke="var(--c-solar)"
              strokeWidth="1.9"
              strokeDasharray="5 4"
              strokeLinecap="round"
              opacity=".85"
              data-series="solar-plan"
            />
          ))}
        </>
      ) : (
        <path
          className="draw"
          pathLength={1}
          d={smooth(solarPoints)}
          fill="none"
          stroke="var(--c-solar)"
          strokeWidth="2"
          strokeLinecap="round"
        />
      )}

      <circle
        cx={x(peakIndex)}
        cy={ySolar(peakKw)}
        r="3.5"
        fill="#fff"
        stroke="var(--c-solar)"
        strokeWidth="2"
      />
      {showPeakLabel && (
        <text x={x(peakIndex)} y={ySolar(peakKw) - 10} textAnchor="middle" className="em">
          {`${peakKw.toFixed(1)} kW`}
        </text>
      )}

      {/* Home load curve (solid actual vs dashed plan) */}
      <path
        d={smooth(loadPoints)}
        className="halo"
        fill="none"
        strokeWidth="5"
        strokeLinejoin="round"
        strokeLinecap="round"
        opacity=".85"
      />
      {loadSegs ? (
        <>
          {loadSegs.actualPaths.map((d, idx) => (
            <path
              key={`la-${idx}`}
              d={d}
              fill="none"
              stroke="var(--text)"
              strokeWidth="2.2"
              strokeLinejoin="round"
              strokeLinecap="round"
              data-series="load-actual"
            />
          ))}
          {loadSegs.planPaths.map((d, idx) => (
            <path
              key={`lp-${idx}`}
              d={d}
              fill="none"
              stroke="var(--text)"
              strokeWidth="1.9"
              strokeDasharray="5 4"
              strokeLinejoin="round"
              strokeLinecap="round"
              opacity=".8"
              data-series="load-plan"
            />
          ))}
        </>
      ) : (
        <path
          className="draw"
          pathLength={1}
          d={smooth(loadPoints)}
          fill="none"
          stroke="var(--text)"
          strokeWidth="2"
          strokeLinejoin="round"
          strokeLinecap="round"
        />
      )}

      {/* Battery SoC area & curve (solid actual vs dashed plan) */}
      {hasActuals ? (
        <>
          <path d={batteryAreaPath} className="fade" fill={`url(#${id}-gb)`} clipPath={`url(#${id}-past)`} />
          <path
            d={batteryAreaPath}
            className="fade"
            fill={`url(#${id}-gb)`}
            opacity=".55"
            clipPath={`url(#${id}-future)`}
          />
        </>
      ) : (
        <path d={batteryAreaPath} className="fade" fill={`url(#${id}-gb)`} />
      )}
      {batSegs ? (
        <>
          {batSegs.actualPaths.map((d, idx) => (
            <path
              key={`ba-${idx}`}
              d={d}
              fill="none"
              stroke="var(--primary)"
              strokeWidth="2.2"
              strokeLinecap="round"
              data-series="battery-actual"
            />
          ))}
          {batSegs.planPaths.map((d, idx) => (
            <path
              key={`bp-${idx}`}
              d={d}
              fill="none"
              stroke="var(--primary)"
              strokeWidth="1.9"
              strokeDasharray="5 4"
              strokeLinecap="round"
              opacity=".8"
              data-series="battery-plan"
            />
          ))}
        </>
      ) : (
        <path
          className="draw"
          pathLength={1}
          d={smooth(batteryPoints)}
          fill="none"
          stroke="var(--primary)"
          strokeWidth="2"
          strokeLinecap="round"
        />
      )}
    </>
  );
});
