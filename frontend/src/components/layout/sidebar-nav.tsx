'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Icon } from '@/components/ui/icon';
import { APP_NAV } from '@/config/nav';
import { useAlerts } from '@/providers/alerts-provider';

const ALERTS_HREF = '/alerts';

/** Grouped app navigation with instant pending feedback and a sliding indicator bar. */
export function SidebarNav({ onNavigate }: { onNavigate: () => void }) {
  const pathname = usePathname();
  const { unreadCount } = useAlerts();
  const navRef = useRef<HTMLElement>(null);
  const indicatorRef = useRef<HTMLSpanElement>(null);
  const placed = useRef(false);
  const [pendingHref, setPendingHref] = useState<string | null>(null);

  useEffect(() => {
    setPendingHref(null);
  }, [pathname]);

  const activeHref = pendingHref ?? pathname;

  const positionIndicator = useCallback(() => {
    const nav = navRef.current;
    const indicator = indicatorRef.current;
    if (!nav || !indicator) return;
    const target =
      nav.querySelector<HTMLElement>(`a[href="${activeHref}"]`) ??
      nav.querySelector<HTMLElement>('a[aria-current="page"]');
    if (!target?.offsetHeight) {
      placed.current = false;
      indicator.style.opacity = '0';
      return;
    }
    // The first placement jumps; later ones slide.
    indicator.style.transition = placed.current ? '' : 'none';
    indicator.style.opacity = '1';
    indicator.style.transform = `translateY(${target.offsetTop + 10}px)`;
    indicator.style.height = `${target.offsetHeight - 20}px`;
    placed.current = true;
  }, [activeHref]);

  useLayoutEffect(() => {
    positionIndicator();
  }, [positionIndicator]);

  useEffect(() => {
    const nav = navRef.current;
    if (!nav || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      positionIndicator();
    });
    observer.observe(nav);
    return () => observer.disconnect();
  }, [positionIndicator]);

  return (
    <nav className="nav" id="nav" aria-label="Main" ref={navRef}>
      {APP_NAV.map((group) => (
        <Fragment key={group.label}>
          <div className="nav-sep">{group.label}</div>
          {group.items.map(({ href, label, icon }) => {
            const isPending = pendingHref === href;
            return (
              <Link
                key={href}
                href={href}
                aria-current={pathname === href ? 'page' : undefined}
                aria-busy={isPending ? 'true' : undefined}
                data-pending={isPending ? 'true' : undefined}
                onClick={(event) => {
                  event.currentTarget.blur();
                  if (href !== pathname) setPendingHref(href);
                  onNavigate();
                }}
              >
                <Icon name={icon} />
                <span>{label}</span>
                {href === ALERTS_HREF && unreadCount > 0 && (
                  <span className="badge b-bad count">{unreadCount}</span>
                )}
              </Link>
            );
          })}
        </Fragment>
      ))}
      <span className="nav-ind" aria-hidden="true" ref={indicatorRef} />
    </nav>
  );
}
