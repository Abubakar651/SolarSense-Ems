'use client';

import { useEffect, useState } from 'react';
import { pad } from '@/lib/format';
import { useSampleClock } from '@/providers/sample-clock-provider';

interface ClockBadgeProps {
  sample: boolean;
  offline?: boolean;
}

/**
 * "Sample data · 15:42" for a replayed day, "Offline · 15:42" when the inverter or browser is
 * offline, and "Live · 15:42" for today's live plan; follows the clock.
 */
export function ClockBadge({ sample, offline = false }: ClockBadgeProps) {
  const { hour, minute } = useSampleClock();
  const [browserOffline, setBrowserOffline] = useState(false);

  useEffect(() => {
    const sync = () => {
      setBrowserOffline(typeof navigator !== 'undefined' && navigator.onLine === false);
    };
    sync();
    window.addEventListener('online', sync);
    window.addEventListener('offline', sync);
    return () => {
      window.removeEventListener('online', sync);
      window.removeEventListener('offline', sync);
    };
  }, []);

  const isOffline = !sample && (offline || browserOffline);
  const badgeClass = sample ? 'b-warn' : isOffline ? 'b-bad' : 'b-ok';
  const label = sample ? 'Sample data' : isOffline ? 'Offline' : 'Live';

  return (
    <span
      className={`badge ${badgeClass}`}
      role={isOffline ? 'status' : undefined}
      style={{ marginLeft: 6 }}
    >
      <span>{`${label} · ${pad(hour)}:${pad(minute)}`}</span>
    </span>
  );
}
