'use client';

import { CountUp } from '@/components/ui/count-up';
import { KpiCard } from '@/components/ui/kpi-card';
import { useInverterReading } from '@/features/dashboard/use-inverter-reading';
import { realBackupEstimate } from '@/lib/backup-hours';
import { useSampleClock } from '@/providers/sample-clock-provider';
import type { BackupEstimateDto } from '@/services/http/dto';
import type { DayPlan } from '@/types/domain/energy';
import type { InverterReading } from '@/types/domain/inverter';

interface BackupKpiProps {
  plan: DayPlan;
  initialReading?: InverterReading | null;
  readInverter?: () => Promise<InverterReading>;
  backupEstimate?: BackupEstimateDto | null;
}

const NOOP_READ = async (): Promise<InverterReading> => ({
  status: 'offline',
  message: 'Inverter offline',
});

/** Hours the battery could carry the home right now (seasonal blackout-aware TTE estimate). */
export function BackupKpi({
  plan,
  initialReading = null,
  readInverter,
  backupEstimate = null,
}: BackupKpiProps) {
  const { hour } = useSampleClock();
  const reading = useInverterReading(initialReading, readInverter ?? NOOP_READ);
  const offline = reading?.status === 'offline';
  const est = realBackupEstimate(plan, hour, reading);
  const displayHours = !offline && backupEstimate ? backupEstimate.display_hours : est.hours;
  const subLabel = !offline && backupEstimate ? backupEstimate.basis_label : est.sub;

  return (
    <KpiCard
      label="Backup time now"
      value={
        offline ? (
          <span aria-label="Not available">—</span>
        ) : (
          <>
            <CountUp value={displayHours} />
            <small>hours</small>
          </>
        )
      }
      sub={offline ? 'Inverter offline' : subLabel}
    />
  );
}
