'use client';

import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react';
import { cn } from '@/lib/cn';
import {
  buildNodePopoverData,
  type FlowDetailContext,
  type FlowNodeId,
} from './flow-details';
import type { FlowValues } from './flow-diagram';

export interface FlowHotspotDef {
  id: FlowNodeId;
  label: string;
  /** Position in % of the SVG stage box. */
  left: number;
  top: number;
  width: number;
  height: number;
  /** Preferred side for the popover card relative to the hotspot. */
  placement: 'left' | 'right' | 'top' | 'bottom';
}

interface FlowStageProps {
  className?: string;
  values: FlowValues;
  detail?: FlowDetailContext;
  gridDown?: boolean;
  hotspots: readonly FlowHotspotDef[];
  children: (activeNode: FlowNodeId | null) => ReactNode;
}

const LEAVE_DELAY_MS = 140;

function popoverStyle(hotspot: FlowHotspotDef, accentColor: string): CSSProperties {
  const cx = hotspot.left + hotspot.width / 2;
  const cy = hotspot.top + hotspot.height / 2;
  const style: CSSProperties = { ['--pop-accent' as string]: accentColor };
  const preferUp = cy >= 48;

  switch (hotspot.placement) {
    case 'right': {
      const leftPct = Math.min(hotspot.left + hotspot.width + 2, 54);
      return preferUp
        ? { ...style, left: `${leftPct}%`, bottom: `${Math.max(4, Math.min(100 - (hotspot.top + hotspot.height) + 4, 24))}%` }
        : { ...style, left: `${leftPct}%`, top: `${Math.max(4, Math.min(cy - 14, 28))}%` };
    }
    case 'left': {
      const rightPct = Math.max(100 - hotspot.left + 2, 46);
      return preferUp
        ? { ...style, right: `${Math.min(rightPct, 54)}%`, bottom: `${Math.max(4, Math.min(100 - (hotspot.top + hotspot.height) + 4, 24))}%` }
        : { ...style, right: `${Math.min(rightPct, 54)}%`, top: `${Math.max(4, Math.min(cy - 14, 28))}%` };
    }
    case 'top': {
      return {
        ...style,
        left: `${Math.max(4, Math.min(cx - 21, 52))}%`,
        bottom: `${Math.max(6, 100 - hotspot.top + 3)}%`,
      };
    }
    case 'bottom':
    default: {
      return {
        ...style,
        left: `${Math.max(4, Math.min(cx - 21, 52))}%`,
        top: `${Math.min(hotspot.top + hotspot.height + 2.5, 42)}%`,
      };
    }
  }
}

function ariaSummary(id: FlowNodeId, values: FlowValues, gridDown: boolean): string {
  const d = values.decimals ?? 1;
  switch (id) {
    case 'solar':
      return `Inspect Solar details: ${values.solarKw.toFixed(d)} kW`;
    case 'battery': {
      const state =
        values.chargeKw > 0
          ? `charging ${values.chargeKw.toFixed(d)} kW`
          : (values.dischargeKw ?? 0) > 0
            ? `discharging ${(values.dischargeKw ?? 0).toFixed(d)} kW`
            : 'idle';
      return `Inspect Battery details: ${values.soc}%, ${state}`;
    }
    case 'grid': {
      if (gridDown) return 'Inspect Grid details: Grid down';
      if (values.gridKw > 0) return `Inspect Grid details: importing ${values.gridKw.toFixed(d)} kW`;
      if (values.exportKw > 0) return `Inspect Grid details: exporting ${values.exportKw.toFixed(d)} kW`;
      return 'Inspect Grid details: idle';
    }
    case 'home':
      return `Inspect Home details: using ${values.loadKw.toFixed(d)} kW`;
    case 'inverter':
      return 'Inspect Inverter details';
  }
}

/**
 * Interactive stage wrapping either HouseFlow or FlowDiagram with accessible
 * hover / keyboard-focus / click-to-pin telemetry popovers (WCAG 1.4.13 compliant).
 */
export function FlowStage({
  className,
  values,
  detail,
  gridDown = false,
  hotspots,
  children,
}: FlowStageProps) {
  const baseId = useId();
  const stageRef = useRef<HTMLDivElement>(null);
  const leaveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [hoverNode, setHoverNode] = useState<FlowNodeId | null>(null);
  const [pinnedNode, setPinnedNode] = useState<FlowNodeId | null>(null);

  const activeNode = pinnedNode ?? hoverNode;
  const activeHotspot = activeNode ? hotspots.find((h) => h.id === activeNode) ?? null : null;
  const popoverData = activeNode ? buildNodePopoverData(activeNode, values, detail, gridDown) : null;
  const popoverId = `${baseId}-popover`;

  const clearLeaveTimer = () => {
    if (leaveTimer.current !== null) {
      clearTimeout(leaveTimer.current);
      leaveTimer.current = null;
    }
  };

  const scheduleLeave = () => {
    clearLeaveTimer();
    leaveTimer.current = setTimeout(() => setHoverNode(null), LEAVE_DELAY_MS);
  };

  useEffect(() => {
    return () => clearLeaveTimer();
  }, []);

  useEffect(() => {
    if (!activeNode) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPinnedNode(null);
        setHoverNode(null);
      }
    };
    const onPointerDown = (e: PointerEvent) => {
      if (stageRef.current && !stageRef.current.contains(e.target as Node)) {
        setPinnedNode(null);
        setHoverNode(null);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('pointerdown', onPointerDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('pointerdown', onPointerDown);
    };
  }, [activeNode]);

  return (
    <div
      ref={stageRef}
      className={cn('flow-stage', activeNode !== null && 'has-active', className)}
    >
      {children(activeNode)}

      <div className="flow-hotspots" role="group" aria-label="Interactive energy flow components">
        {hotspots.map((hotspot) => {
          const isOpen = activeNode === hotspot.id;
          const isPinned = pinnedNode === hotspot.id;
          return (
            <button
              key={hotspot.id}
              type="button"
              className={cn(
                'flow-hotspot',
                isOpen && 'is-active',
                isPinned && 'is-pinned',
              )}
              style={{
                left: `${hotspot.left}%`,
                top: `${hotspot.top}%`,
                width: `${hotspot.width}%`,
                height: `${hotspot.height}%`,
              }}
              aria-label={ariaSummary(hotspot.id, values, gridDown)}
              aria-expanded={isOpen}
              aria-controls={isOpen ? popoverId : undefined}
              onPointerEnter={(e) => {
                if (e.pointerType !== 'mouse') return;
                clearLeaveTimer();
                setHoverNode(hotspot.id);
              }}
              onPointerLeave={(e) => {
                if (e.pointerType !== 'mouse') return;
                scheduleLeave();
              }}
              onFocus={() => {
                clearLeaveTimer();
                setHoverNode(hotspot.id);
              }}
              onBlur={() => {
                scheduleLeave();
              }}
              onClick={() => {
                clearLeaveTimer();
                setPinnedNode((prev) => (prev === hotspot.id ? null : hotspot.id));
              }}
            >
              <span className="sr-only">{hotspot.label}</span>
            </button>
          );
        })}
      </div>

      {activeNode && activeHotspot && popoverData && (
        <div
          id={popoverId}
          role="region"
          aria-label={`${popoverData.title} details`}
          className={cn('flow-popover', `place-${activeHotspot.placement}`)}
          style={popoverStyle(activeHotspot, popoverData.accentColor)}
          onPointerEnter={clearLeaveTimer}
          onPointerLeave={(e) => {
            if (e.pointerType !== 'mouse') return;
            scheduleLeave();
          }}
        >
          <div className="flow-popover-head">
            <div>
              <div className="flow-popover-title">{popoverData.title}</div>
              <div className="flow-popover-sub">{popoverData.subtitle}</div>
            </div>
            <span className={`badge b-${popoverData.badge.tone}`}>
              {popoverData.badge.text}
            </span>
          </div>
          <dl className="flow-popover-rows">
            {popoverData.rows.map((row) => (
              <div key={row.label}>
                <dt>{row.label}</dt>
                <dd className="num">{row.value}</dd>
              </div>
            ))}
          </dl>
          {popoverData.footer && (
            <p className="flow-popover-foot">{popoverData.footer}</p>
          )}
        </div>
      )}

      <div className={cn('flow-hint', activeNode && 'is-hidden')} aria-hidden="true">
        Hover or tap any component for live details
      </div>
    </div>
  );
}
