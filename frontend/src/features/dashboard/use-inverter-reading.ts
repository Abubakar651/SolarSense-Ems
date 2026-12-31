'use client';

import { useEffect, useState } from 'react';
import type { InverterReading } from '@/types/domain/inverter';

const POLL_MS = 15_000;
const UNREADABLE: InverterReading = { status: 'offline', message: 'The inverter reading failed.' };

/**
 * The latest inverter reading, refreshed every 15 s while the tab is visible and immediately when
 * returning to the tab (`visibilitychange`). A failed poll counts as offline. Null (sample data) never polls.
 */
export function useInverterReading(
  initial: InverterReading | null,
  read: () => Promise<InverterReading>,
): InverterReading | null {
  const [reading, setReading] = useState(initial);
  useEffect(() => {
    if (initial === null) return;
    let active = true;
    let inFlight = false;
    const refresh = () => {
      if (document.hidden || inFlight) return;
      inFlight = true;
      read().then(
        (next) => {
          inFlight = false;
          if (active) setReading(next);
        },
        () => {
          inFlight = false;
          if (active) setReading(UNREADABLE);
        },
      );
    };
    const onVisibilityChange = () => {
      if (!document.hidden) refresh();
    };
    const timer = window.setInterval(refresh, POLL_MS);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      active = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [initial, read]);
  return reading;
}
