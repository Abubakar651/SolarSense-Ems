'use client';

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react';
import { cn } from '@/lib/cn';
import {
  FLOW_ACTIVE_KW,
  buildNodePopoverData,
  type FlowDetailContext,
  type FlowNodeId,
} from './flow-details';
import type { FlowValues } from './flow-diagram';

export interface FlowHotspotDef {
  id: FlowNodeId;
  label: string;
  /** Position in % of the SVG viewBox canvas (0..100). */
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
const VIEWPORT_MARGIN = 12;
const ANCHOR_GAP = 10;
const MOBILE_BREAKPOINT = 640;

function clamp(v: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, v));
}

function computeFixedCoords(
  anchor: DOMRect,
  popW: number,
  popH: number,
  placement: FlowHotspotDef['placement'],
  vw: number,
  vh: number,
): { left: number; top: number } {
  const maxLeft = Math.max(VIEWPORT_MARGIN, vw - popW - VIEWPORT_MARGIN);
  const maxTop = Math.max(VIEWPORT_MARGIN, vh - popH - VIEWPORT_MARGIN);
  const centerX = anchor.left + anchor.width / 2 - popW / 2;
  const centerY = anchor.top + anchor.height / 2 - popH / 2;

  switch (placement) {
    case 'right': {
      const rightCandidate = anchor.right + ANCHOR_GAP;
      const leftCandidate = anchor.left - popW - ANCHOR_GAP;
      const left =
        rightCandidate <= maxLeft
          ? rightCandidate
          : leftCandidate >= VIEWPORT_MARGIN
            ? leftCandidate
            : clamp(rightCandidate, VIEWPORT_MARGIN, maxLeft);
      return { left, top: clamp(centerY, VIEWPORT_MARGIN, maxTop) };
    }
    case 'left': {
      const leftCandidate = anchor.left - popW - ANCHOR_GAP;
      const rightCandidate = anchor.right + ANCHOR_GAP;
      const left =
        leftCandidate >= VIEWPORT_MARGIN
          ? leftCandidate
          : rightCandidate <= maxLeft
            ? rightCandidate
            : clamp(leftCandidate, VIEWPORT_MARGIN, maxLeft);
      return { left, top: clamp(centerY, VIEWPORT_MARGIN, maxTop) };
    }
    case 'top': {
      const topCandidate = anchor.top - popH - ANCHOR_GAP;
      const bottomCandidate = anchor.bottom + ANCHOR_GAP;
      const top =
        topCandidate >= VIEWPORT_MARGIN
          ? topCandidate
          : bottomCandidate <= maxTop
            ? bottomCandidate
            : clamp(topCandidate, VIEWPORT_MARGIN, maxTop);
      return { left: clamp(centerX, VIEWPORT_MARGIN, maxLeft), top };
    }
    case 'bottom':
    default: {
      const bottomCandidate = anchor.bottom + ANCHOR_GAP;
      const topCandidate = anchor.top - popH - ANCHOR_GAP;
      const top =
        bottomCandidate <= maxTop
          ? bottomCandidate
          : topCandidate >= VIEWPORT_MARGIN
            ? topCandidate
            : clamp(bottomCandidate, VIEWPORT_MARGIN, maxTop);
      return { left: clamp(centerX, VIEWPORT_MARGIN, maxLeft), top };
    }
  }
}

function ariaSummary(id: FlowNodeId, values: FlowValues, gridDown: boolean): string {
  const d = values.decimals ?? 1;
  switch (id) {
    case 'solar':
      return `Inspect Solar details: ${values.solarKw.toFixed(d)} kW`;
    case 'battery': {
      const charging = values.chargeKw >= FLOW_ACTIVE_KW;
      const discharging = !charging && (values.dischargeKw ?? 0) >= FLOW_ACTIVE_KW;
      const state = charging
        ? `charging ${values.chargeKw.toFixed(d)} kW`
        : discharging
          ? `discharging ${(values.dischargeKw ?? 0).toFixed(d)} kW`
          : 'idle';
      return `Inspect Battery details: ${values.soc}%, ${state}`;
    }
    case 'grid': {
      if (gridDown) return 'Inspect Grid details: Grid down';
      if (values.gridKw >= FLOW_ACTIVE_KW) {
        return `Inspect Grid details: importing ${values.gridKw.toFixed(d)} kW`;
      }
      if (values.exportKw >= FLOW_ACTIVE_KW) {
        return `Inspect Grid details: exporting ${values.exportKw.toFixed(d)} kW`;
      }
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
 *
 * The SVG and `.flow-hotspots` share an exact `.flow-canvas` wrapper so hotspot
 * percentages map 1:1 to the SVG viewBox, and popovers clamp to the viewport so
 * they never clip off card or screen edges.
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
  const popoverRef = useRef<HTMLDivElement>(null);
  const buttonRefs = useRef<Partial<Record<FlowNodeId, HTMLButtonElement | null>>>({});
  const leaveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [hoverNode, setHoverNode] = useState<FlowNodeId | null>(null);
  const [pinnedNode, setPinnedNode] = useState<FlowNodeId | null>(null);
  const [fixedPos, setFixedPos] = useState<{ left: number; top: number } | null>(null);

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

  const updatePopoverPosition = useCallback(() => {
    if (!activeNode || !activeHotspot || typeof window === 'undefined') {
      setFixedPos(null);
      return;
    }
    if (window.innerWidth <= MOBILE_BREAKPOINT) {
      setFixedPos(null);
      return;
    }
    const anchorEl = buttonRefs.current[activeNode];
    const popEl = popoverRef.current;
    if (!anchorEl) return;
    const anchor = anchorEl.getBoundingClientRect();
    const popW = popEl?.offsetWidth || 296;
    const popH = popEl?.offsetHeight || 240;
    setFixedPos(
      computeFixedCoords(
        anchor,
        popW,
        popH,
        activeHotspot.placement,
        window.innerWidth,
        window.innerHeight,
      ),
    );
  }, [activeNode, activeHotspot]);

  useLayoutEffect(() => {
    updatePopoverPosition();
  }, [updatePopoverPosition, values.soc, values.solarKw, values.loadKw]);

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
      if (
        stageRef.current &&
        !stageRef.current.contains(e.target as Node) &&
        !(popoverRef.current && popoverRef.current.contains(e.target as Node))
      ) {
        setPinnedNode(null);
        setHoverNode(null);
      }
    };
    window.addEventListener('resize', updatePopoverPosition);
    window.addEventListener('scroll', updatePopoverPosition, true);
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('pointerdown', onPointerDown);
    return () => {
      window.removeEventListener('resize', updatePopoverPosition);
      window.removeEventListener('scroll', updatePopoverPosition, true);
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('pointerdown', onPointerDown);
    };
  }, [activeNode, updatePopoverPosition]);

  const popoverInlineStyle: CSSProperties | undefined = popoverData
    ? {
        ['--pop-accent' as string]: popoverData.accentColor,
        ...(fixedPos
          ? { position: 'fixed', left: `${Math.round(fixedPos.left)}px`, top: `${Math.round(fixedPos.top)}px` }
          : {}),
      }
    : undefined;

  return (
    <div
      ref={stageRef}
      className={cn('flow-stage', activeNode !== null && 'has-active', className)}
    >
      <div className="flow-canvas">
        {children(activeNode)}

        <div className="flow-hotspots" role="group" aria-label="Interactive energy flow components">
          {hotspots.map((hotspot) => {
            const isOpen = activeNode === hotspot.id;
            const isPinned = pinnedNode === hotspot.id;
            return (
              <button
                key={hotspot.id}
                ref={(el) => {
                  buttonRefs.current[hotspot.id] = el;
                }}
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
      </div>

      {activeNode && activeHotspot && popoverData && (
        <div
          ref={popoverRef}
          id={popoverId}
          role="region"
          aria-label={`${popoverData.title} details`}
          className={cn('flow-popover', `place-${activeHotspot.placement}`)}
          style={popoverInlineStyle}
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
