import type { Metadata } from 'next';
import { attentionItems } from '@/features/dashboard/attention';
import {
  inspectVideoFrameAction,
  readInverterAction,
  readTodaySavingsAction,
} from '@/features/dashboard/actions';
import { DashboardLive } from '@/features/dashboard/components/dashboard-live';
import { zeroDayPlan } from '@/features/dashboard/view-model';
import { CollectingBadge } from '@/features/history/components/collecting-badge';
import { firstName, greetingForHour, hourInKarachi } from '@/features/dashboard/greeting';
import { getServices } from '@/services';
import {
  fetchBackupEstimate,
  fetchLiveWeather,
  fetchTodaySavings,
} from '@/services/repositories/insights.http';

export const metadata: Metadata = { title: 'Dashboard' };

const PLAN_UNAVAILABLE_MESSAGE =
  "Today's plan isn't available right now: the weather forecast it is made from couldn't be fetched.";

export default async function DashboardPage() {
  const { account, energy, panels, outage, inverter } = getServices();
  const [user, planResult, soiling, outageData, weather, backupEstimate, todaySavings] =
    await Promise.all([
      account.getMe(),
      energy.getDayPlan(),
      panels.getSoiling(),
      outage.getOutage(),
      fetchLiveWeather(),
      fetchBackupEstimate(),
      fetchTodaySavings(),
    ]);
  const title = `${greetingForHour(hourInKarachi(new Date()))}, ${firstName(user.name)}`;
  const ready = planResult.status === 'ready';
  const plan = ready ? planResult.plan : zeroDayPlan();
  // A replayed sample day has no matching live inverter; real sites still fetch live readings while collecting/unavailable.
  const initialReading = !plan.isSample ? await inverter.getLive() : null;

  return (
    <section data-route="dashboard">
      <DashboardLive
        plan={plan}
        attention={attentionItems(plan, soiling, outageData)}
        initialReading={initialReading}
        readInverter={readInverterAction}
        inspectFrame={inspectVideoFrameAction}
        headerTitle={title}
        weather={weather}
        backupEstimate={backupEstimate}
        initialTodaySavings={todaySavings}
        readTodaySavings={readTodaySavingsAction}
        headerExtra={
          !ready ? (
            <CollectingBadge
              result={{ status: planResult.status, loggedDays: 0 }}
              unavailableMessage={PLAN_UNAVAILABLE_MESSAGE}
            />
          ) : null
        }
      />
    </section>
  );
}
