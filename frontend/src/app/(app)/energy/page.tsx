import type { Metadata } from 'next';
import { PageHeader } from '@/components/ui/page-header';
import { EnergyMonitoringCard } from '@/features/energy/components/energy-monitoring-card';
import { PowerCurveCard } from '@/features/energy/components/power-curve-card';
import { SolarCalendar } from '@/features/energy/components/solar-calendar';
import { YearComparisonCard } from '@/features/energy/components/year-comparison-card';
import { zeroEnergyHistory } from '@/features/energy/monitoring';
import { CollectingBadge } from '@/features/history/components/collecting-badge';
import { FreshnessBadge } from '@/features/history/components/freshness-badge';
import { todayInKarachi } from '@/lib/freshness';
import { getServices } from '@/services';

export const metadata: Metadata = { title: 'Energy' };

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

export default async function EnergyPage({
  searchParams,
}: {
  searchParams: Promise<{ date?: string | string[] }>;
}) {
  const { date } = await searchParams;
  const day = typeof date === 'string' && ISO_DATE.test(date) ? date : undefined;
  const { energy, inverter } = getServices();
  const [history, curve, liveReading] = await Promise.all([
    energy.getEnergyHistory(),
    energy.getDayCurve(day),
    inverter.getLive().catch(() => null),
  ]);
  const data = history.status === 'ready' ? history.data : zeroEnergyHistory();

  // Merge today's live solar total into the Daily solar calendar so today's cell is never blank.
  let calendarDays = data.days;
  if (liveReading?.status === 'online' && !liveReading.isSample) {
    const liveToday = liveReading.data.timestamp.slice(0, 10) || todayInKarachi(new Date());
    const hasToday = calendarDays.some((d) => d.date === liveToday);
    if (!hasToday && liveReading.data.todayPvKwh > 0) {
      calendarDays = [
        ...calendarDays,
        {
          date: liveToday,
          solarKwh: liveReading.data.todayPvKwh,
          loadKwh: liveReading.data.todayLoadKwh,
          importKwh: liveReading.data.todayImportKwh,
          exportKwh: liveReading.data.todayExportKwh,
          batteryChargedKwh: liveReading.data.todayBatteryChargeKwh,
          batteryDischargedKwh: liveReading.data.todayBatteryDischargeKwh,
        },
      ];
    }
  }

  return (
    <section data-route="energy">
      <PageHeader title="Energy">
        {history.status === 'ready' ? (
          <FreshnessBadge freshness={history.freshness} />
        ) : (
          <CollectingBadge result={history} />
        )}
      </PageHeader>
      <div className="grid">
        {curve && <PowerCurveCard curve={curve} />}
        <EnergyMonitoringCard history={data} />
        <YearComparisonCard months={data.months} />
        <SolarCalendar days={calendarDays} />
      </div>
    </section>
  );
}
