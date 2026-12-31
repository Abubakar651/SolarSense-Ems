'use server';

import { attempt, fail, ok, text, type ActionResult } from '@/services/http/action-result';
import { apiFetch, apiGet } from '@/services/http/client';
import type { TodaySavingsDto } from '@/services/http/dto';
import { usingMocks } from '@/services/mode';
import { getServices } from '@/services';
import type { InverterReading } from '@/types/domain/inverter';

/** Full 5-class optical diagnostic returned for one CCTV video frame. */
export interface VisionFrameVerdict {
  condition: string;
  confidence: number;
  severity: string;
  requiresCleaning: boolean;
  estimatedDeratePr: number;
  allProbabilities: Record<string, number>;
  estimatedDailyKwhLost: number;
  estimatedDailyPkrLost: number;
  projectedLossBeforeRainPkr: number;
  washCostPkr: number;
  recommendedAction: string;
  inferenceTimeMs: number;
  isOod?: boolean;
  oodCosine?: number | null;
  entropy?: number;
  roiApplied?: boolean;
  soilingTier?: string;
  tierLabel?: string;
  fusionMode?: string;
  electricalPrLossPct?: number | null;
  emaFrames?: number;
  maskApplied?: boolean;
}

export interface InspectFrameOptions {
  streamId?: string;
  useStationMask?: boolean;
  resetStream?: boolean;
}

interface InspectFrameDto {
  condition: string;
  confidence: number;
  severity: string;
  requires_cleaning: boolean;
  estimated_derate_pr: number;
  all_probabilities: Record<string, number>;
  estimated_daily_kwh_lost: number;
  estimated_daily_pkr_lost: number;
  projected_loss_before_rain_pkr: number;
  wash_cost_pkr: number;
  recommended_action: string;
  inference_time_ms: number;
  is_ood?: boolean;
  ood_cosine?: number | null;
  entropy?: number;
  roi_applied?: boolean;
  soiling_tier?: string;
  tier_label?: string;
  fusion_mode?: string;
  electrical_pr_loss_pct?: number | null;
  ema_frames?: number;
  mask_applied?: boolean;
}

const MAX_DATA_URL_CHARS = 11_000_000;
const VISION_TIMEOUT_MS = 30_000;
const PRESERVED_VISION_ERRORS = new Set([
  'validation_error',
  'not_authenticated',
  'site_not_found',
  'rate_limited',
  'api_unreachable',
]);

/** Polled by the dashboard so the "now" tiles follow the inverter. An unreachable inverter comes back as offline. */
export async function readInverterAction(): Promise<InverterReading> {
  return getServices().inverter.getLive();
}

/** Polled by the dashboard to keep live so-far ToU savings and Chart actuals fresh. */
export async function readTodaySavingsAction(): Promise<TodaySavingsDto | null> {
  if (usingMocks()) return null;
  try {
    return await apiGet<TodaySavingsDto>('/api/insights/today-savings');
  } catch {
    return null;
  }
}

/** Sends one captured video frame (data:image/* URL) to POST /api/vision/inspect for EfficientNet-B2 classification. */
export async function inspectVideoFrameAction(
  dataUrl: unknown,
  useTta = true,
  options?: InspectFrameOptions,
): Promise<ActionResult<VisionFrameVerdict | null>> {
  if (usingMocks()) return ok(null);
  const image = text(dataUrl, MAX_DATA_URL_CHARS);
  if (!image || !image.startsWith('data:image/')) return fail('validation_error');
  const result = await attempt(() =>
    apiFetch<InspectFrameDto>('/api/vision/inspect', {
      method: 'POST',
      body: {
        base64_image: image,
        use_tta: Boolean(useTta),
        stream_id: options?.streamId ?? 'station-904a-cctv',
        use_station_mask: options?.useStationMask ?? true,
        reset_stream: Boolean(options?.resetStream ?? false),
      },
      timeoutMs: VISION_TIMEOUT_MS,
    }),
  );
  if (!result.ok) {
    return PRESERVED_VISION_ERRORS.has(result.code) ? result : fail('vision_unavailable');
  }
  const dto = result.data;
  return ok({
    condition: dto.condition,
    confidence: dto.confidence,
    severity: dto.severity,
    requiresCleaning: dto.requires_cleaning,
    estimatedDeratePr: dto.estimated_derate_pr,
    allProbabilities: dto.all_probabilities,
    estimatedDailyKwhLost: dto.estimated_daily_kwh_lost,
    estimatedDailyPkrLost: dto.estimated_daily_pkr_lost,
    projectedLossBeforeRainPkr: dto.projected_loss_before_rain_pkr,
    washCostPkr: dto.wash_cost_pkr,
    recommendedAction: dto.recommended_action,
    inferenceTimeMs: dto.inference_time_ms,
    isOod: dto.is_ood ?? false,
    oodCosine: dto.ood_cosine ?? null,
    entropy: dto.entropy ?? 0,
    roiApplied: dto.roi_applied ?? false,
    soilingTier: dto.soiling_tier,
    tierLabel: dto.tier_label,
    fusionMode: dto.fusion_mode,
    electricalPrLossPct: dto.electrical_pr_loss_pct ?? null,
    emaFrames: dto.ema_frames ?? 1,
    maskApplied: dto.mask_applied ?? false,
  });
}
