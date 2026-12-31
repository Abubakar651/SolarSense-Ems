'use client';

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';
import { CardHeader } from '@/components/ui/card-header';
import { Icon } from '@/components/ui/icon';
import type { ActionResult } from '@/services/http/action-result';
import type { VisionFrameVerdict } from '../actions';
import {
  CONDITION_LABELS,
  PanelVisionDiagnostics,
  conditionTone,
  type ScanState,
} from './panel-vision-diagnostics';

const DEFAULT_VIDEO_SRC = '/media/station-panels-cctv.mp4';
const AUTO_SCAN_INTERVAL_MS = 3000;
const CAPTURE_WIDTH_PX = 848;

// Station LHR-RES-01 (904-A JT) rooftop polygon overlay in % (viewBox 0 0 100 100)
const PANEL_ZONE_POLYGONS = [
  { id: 'left-wing', label: 'Left wing', points: '16,45 43,45 29,96 1,84' },
  { id: 'right-wing', label: 'Right wing', points: '62,45 87,45 99,84 74,96' },
  { id: 'upper-rows', label: 'Upper rows', points: '28,25 70,25 82,45 19,45' },
] as const;
const EXCLUSION_ZONE_POINTS = '42,46 63,46 74,99 29,99';

interface PanelVisionCardProps {
  inspectFrame: (dataUrl: string, useTta?: boolean) => Promise<ActionResult<VisionFrameVerdict | null>>;
  videoSrc?: string;
}

function formatVideoTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '00:00';
  const whole = Math.floor(seconds);
  const mins = Math.floor(whole / 60);
  const secs = whole % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

/** Captures the active video frame to a JPEG data URL, or null when the frame isn't decoded yet. */
function captureVideoFrame(video: HTMLVideoElement, canvas: HTMLCanvasElement): string | null {
  if (video.readyState < 2 || video.videoWidth <= 0 || video.videoHeight <= 0) return null;
  const width = Math.min(video.videoWidth, CAPTURE_WIDTH_PX);
  const height = Math.max(1, Math.round((width * video.videoHeight) / video.videoWidth));
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  if (!ctx) return null;
  ctx.drawImage(video, 0, 0, width, height);
  const dataUrl = canvas.toDataURL('image/jpeg', 0.9);
  return dataUrl.startsWith('data:image/') ? dataUrl : null;
}

/**
 * Live rooftop CCTV video player coupled with frame-by-frame PyTorch EfficientNet-B2 inspection
 * (`POST /api/vision/inspect`), displaying real defect probabilities and cleaning economics on /dashboard.
 */
export function PanelVisionCard({ inspectFrame, videoSrc = DEFAULT_VIDEO_SRC }: PanelVisionCardProps) {
  const cardRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const isInViewRef = useRef(false);
  const userPausedRef = useRef(false);
  const programmaticPauseRef = useRef(false);

  const [isInView, setIsInView] = useState(false);
  const [autoScan, setAutoScan] = useState(true);
  const [useTta, setUseTta] = useState(true);
  const [showZones, setShowZones] = useState(true);
  const [isInspecting, setIsInspecting] = useState(false);
  const [frameTime, setFrameTime] = useState('00:00');
  const [scan, setScan] = useState<ScanState>({ status: 'scanning', verdict: null });

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const el = cardRef.current;
    if (!el) return;
    if (typeof IntersectionObserver === 'undefined') {
      isInViewRef.current = true;
      setIsInView(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (!entry) return;
        const visible = entry.isIntersecting;
        isInViewRef.current = visible;
        setIsInView(visible);
      },
      { threshold: 0.05 },
    );
    observer.observe(el);
    return () => {
      observer.disconnect();
    };
  }, []);

  const runInspection = useCallback(async () => {
    const video = videoRef.current;
    if (!video || inFlightRef.current) return;
    if (!canvasRef.current) canvasRef.current = document.createElement('canvas');
    const dataUrl = captureVideoFrame(video, canvasRef.current);
    if (!dataUrl) return;

    inFlightRef.current = true;
    setIsInspecting(true);
    const capturedAt = formatVideoTime(video.currentTime);
    setScan((prev) => ({
      status: 'scanning',
      verdict: 'verdict' in prev ? prev.verdict : null,
    }));

    try {
      const result = await inspectFrame(dataUrl, useTta);
      if (!mountedRef.current) return;
      if (!result.ok) {
        setScan((prev) => ({
          status: 'error',
          message: result.error,
          verdict: 'verdict' in prev ? prev.verdict : null,
        }));
        return;
      }
      setFrameTime(capturedAt);
      setScan(result.data === null ? { status: 'demo' } : { status: 'ready', verdict: result.data });
    } catch {
      if (!mountedRef.current) return;
      setScan((prev) => ({
        status: 'error',
        message: 'Could not run EfficientNet-B2 vision inspection on this video frame.',
        verdict: 'verdict' in prev ? prev.verdict : null,
      }));
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current) setIsInspecting(false);
    }
  }, [inspectFrame, useTta]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    if (!isInView) {
      if (!video.paused) {
        programmaticPauseRef.current = true;
        video.pause();
      }
      return;
    }
    if (video.paused && !userPausedRef.current) {
      const playPromise = video.play?.();
      if (playPromise && typeof playPromise.catch === 'function') {
        playPromise.catch(() => {});
      }
    }
    if (video.readyState >= 2 && !inFlightRef.current) {
      void runInspection();
    }
  }, [isInView, runInspection]);

  useEffect(() => {
    if (!autoScan || !isInView) return;
    const timer = window.setInterval(() => {
      if (!isInViewRef.current) return;
      const video = videoRef.current;
      if (!video || video.paused || video.ended) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      void runInspection();
    }, AUTO_SCAN_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [autoScan, isInView, runInspection]);

  const verdict = 'verdict' in scan ? scan.verdict : null;
  const liveActive = autoScan && isInView;
  const statusLabel = !autoScan ? 'Manual scan' : isInView ? 'Live ML active' : 'Paused offscreen';

  return (
    <div ref={cardRef} className="card cctv-card" data-testid="panel-vision-card">
      <CardHeader
        title="Rooftop CCTV vision"
        subtitle="EfficientNet-B2 live optical defect inspection on Station LHR-RES-01"
        action={
          <div className="row">
            <span className={`badge ${liveActive ? 'b-ok' : 'b-neutral'}`}>
              {liveActive && <span className="dot live" />}
              {statusLabel}
            </span>
            <Link className="btn btn-sm cctv-health-link" href="/panels">
              Panel health
              <Icon name="arrow" style={{ width: 14, height: 14 }} />
            </Link>
          </div>
        }
      />

      <div className="cctv-grid">
        <div>
          <div className="cctv-stage">
            <video
              ref={videoRef}
              className="cctv-video"
              src={videoSrc}
              preload="metadata"
              loop
              muted
              playsInline
              controls
              aria-label="Rooftop solar panel CCTV feed"
              onPlay={() => {
                userPausedRef.current = false;
                programmaticPauseRef.current = false;
              }}
              onPause={() => {
                if (programmaticPauseRef.current) {
                  programmaticPauseRef.current = false;
                  return;
                }
                userPausedRef.current = true;
              }}
              onLoadedData={() => {
                if (isInViewRef.current && !verdict && !inFlightRef.current) void runInspection();
              }}
            />
            {showZones && (
              <svg
                className="cctv-zones-overlay"
                viewBox="0 0 100 100"
                preserveAspectRatio="none"
                aria-hidden="true"
                data-testid="cctv-zones-overlay"
              >
                {PANEL_ZONE_POLYGONS.map((zone) => (
                  <polygon
                    key={zone.id}
                    points={zone.points}
                    className={`cctv-zone-panel tone-${verdict?.isOod ? 'warn' : conditionTone(verdict?.severity, verdict?.condition)}`}
                  />
                ))}
                <polygon points={EXCLUSION_ZONE_POINTS} className="cctv-zone-excl" />
              </svg>
            )}
            <div className="cctv-hud">
              <span className="cctv-cam">{`CCTV-01 · 904-A JT · ${frameTime}`}</span>
              {verdict ? (
                <span className={`badge b-${verdict.isOod ? 'warn' : conditionTone(verdict.severity, verdict.condition)}`}>
                  {verdict.isOod
                    ? `Uncertain frame · ${verdict.inferenceTimeMs.toFixed(0)} ms`
                    : `${verdict.tierLabel ?? CONDITION_LABELS[verdict.condition] ?? verdict.condition} · ${verdict.inferenceTimeMs.toFixed(0)} ms`}
                </span>
              ) : scan.status === 'demo' ? (
                <span className="badge b-neutral">Sample demo</span>
              ) : (
                <span className="badge b-info">Analyzing frame…</span>
              )}
            </div>
          </div>

          <div className="cctv-controls">
            <button
              type="button"
              className="btn btn-primary btn-sm cctv-inspect-btn"
              onClick={() => void runInspection()}
              disabled={isInspecting}
              aria-busy={isInspecting}
            >
              <Icon name="camera" />
              {isInspecting ? 'Inspecting…' : 'Inspect frame now'}
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              aria-pressed={autoScan}
              onClick={() => setAutoScan((v) => !v)}
            >
              {autoScan ? 'Auto-scan: On' : 'Auto-scan: Off'}
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              aria-pressed={useTta}
              onClick={() => setUseTta((v) => !v)}
            >
              {useTta ? '2-pass TTA: On' : 'Fast pass'}
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              aria-pressed={showZones}
              onClick={() => setShowZones((v) => !v)}
            >
              {showZones ? 'Zones: On' : 'Zones: Off'}
            </button>
          </div>
        </div>

        <PanelVisionDiagnostics scan={scan} frameTime={frameTime} useTta={useTta} />
      </div>
    </div>
  );
}
