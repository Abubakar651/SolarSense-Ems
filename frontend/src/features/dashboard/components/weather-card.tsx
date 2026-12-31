'use client';

import { useEffect, useId, useRef, useState } from 'react';
import { cn } from '@/lib/cn';
import type { LiveWeatherDto } from '@/services/http/dto';

const LEAVE_DELAY_MS = 140;

function WeatherIcon({ icon, size = 24 }: { icon: string; size?: number }) {
  const s = size;
  switch (icon) {
    case 'clear':
      return (
        <svg width={s} height={s} viewBox="0 0 28 28" aria-hidden="true">
          <circle cx="14" cy="14" r="6" fill="#f59e0b" />
          {[0, 45, 90, 135, 180, 225, 270, 315].map((deg) => (
            <line
              key={deg}
              x1="14"
              y1="3"
              x2="14"
              y2="5.8"
              stroke="#f59e0b"
              strokeWidth="2"
              strokeLinecap="round"
              transform={`rotate(${deg} 14 14)`}
            />
          ))}
        </svg>
      );
    case 'partly-cloudy':
      return (
        <svg width={s} height={s} viewBox="0 0 28 28" aria-hidden="true">
          <circle cx="11.5" cy="10.5" r="4.8" fill="#f59e0b" />
          <line x1="11.5" y1="2.5" x2="11.5" y2="4.5" stroke="#f59e0b" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="5.2" y1="5.2" x2="6.6" y2="6.6" stroke="#f59e0b" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="17.8" y1="5.2" x2="16.4" y2="6.6" stroke="#f59e0b" strokeWidth="1.8" strokeLinecap="round" />
          <path
            d="M9.5 21h10.2a4 4 0 0 0 .5-7.97A5.5 5.5 0 0 0 9.6 12.2 3.8 3.8 0 0 0 9.5 21Z"
            fill="#cbd5e1"
            stroke="#64748b"
            strokeWidth="1.2"
          />
        </svg>
      );
    case 'cloudy':
      return (
        <svg width={s} height={s} viewBox="0 0 28 28" aria-hidden="true">
          <path
            d="M8.5 21h11.2a4.3 4.3 0 0 0 .6-8.55A5.8 5.8 0 0 0 9.1 11.4 4.2 4.2 0 0 0 8.5 21Z"
            fill="#94a3b8"
            stroke="#64748b"
            strokeWidth="1.2"
          />
        </svg>
      );
    case 'rain':
    case 'storm':
      return (
        <svg width={s} height={s} viewBox="0 0 28 28" aria-hidden="true">
          <path
            d="M8.2 17.5h11.6a3.9 3.9 0 0 0 .5-7.76A5.4 5.4 0 0 0 9.2 8.9a3.8 3.8 0 0 0-1 8.6Z"
            fill="#64748b"
          />
          <line x1="10.5" y1="20" x2="9.2" y2="23.5" stroke="#2563eb" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="14.5" y1="20" x2="13.2" y2="23.5" stroke="#2563eb" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="18.5" y1="20" x2="17.2" y2="23.5" stroke="#2563eb" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
      );
    case 'haze':
    default:
      return (
        <svg width={s} height={s} viewBox="0 0 28 28" aria-hidden="true">
          <path
            d="M6.5 14c0-2.5 2-4.2 4.2-4.2 1.8 0 3.2 1.1 4.3 2.7 1.1-1.6 2.5-2.7 4.3-2.7 2.2 0 4.2 1.7 4.2 4.2s-2 4.2-4.2 4.2c-1.8 0-3.2-1.1-4.3-2.7-1.1 1.6-2.5 2.7-4.3 2.7-2.2 0-4.2-1.7-4.2-4.2Z"
            fill="#38bdf8"
            opacity="0.88"
          />
        </svg>
      );
  }
}

/**
 * Compact live Lahore weather badge with hover/focus/click 4-day forecast popover
 * (mirrors GoodWe SEMS+ weather card, backed by verified Open-Meteo + SEMS+ fallback).
 */
export function WeatherCard({ weather }: { weather: LiveWeatherDto | null }) {
  const popoverId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [hoverOpen, setHoverOpen] = useState(false);
  const [pinned, setPinned] = useState(false);

  const open = pinned || hoverOpen;

  const clearTimer = () => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  const scheduleClose = () => {
    clearTimer();
    timerRef.current = setTimeout(() => setHoverOpen(false), LEAVE_DELAY_MS);
  };

  useEffect(() => () => clearTimer(), []);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPinned(false);
        setHoverOpen(false);
      }
    };
    const onPointerDown = (e: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setPinned(false);
        setHoverOpen(false);
      }
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onPointerDown);
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('pointerdown', onPointerDown);
    };
  }, [open]);

  if (!weather) return null;

  const tempRounded = Math.round(weather.temp_c);
  const windRounded = Math.round(weather.wind_kmh);
  const minRounded = Math.round(weather.temp_min_c);
  const maxRounded = Math.round(weather.temp_max_c);

  return (
    <div
      ref={wrapRef}
      className="weather-wrap"
      onPointerEnter={(e) => {
        if (e.pointerType !== 'mouse') return;
        clearTimer();
        setHoverOpen(true);
      }}
      onPointerLeave={(e) => {
        if (e.pointerType !== 'mouse') return;
        scheduleClose();
      }}
    >
      <button
        type="button"
        className={cn('weather-pill', open && 'is-open')}
        aria-expanded={open}
        aria-controls={open ? popoverId : undefined}
        aria-label={`${weather.location} weather: ${weather.condition}, ${tempRounded} degrees Celsius, wind ${windRounded} km/h, humidity ${weather.humidity_pct}%`}
        onFocus={() => {
          clearTimer();
          setHoverOpen(true);
        }}
        onBlur={scheduleClose}
        onClick={() => {
          clearTimer();
          setPinned((prev) => !prev);
        }}
      >
        <WeatherIcon icon={weather.icon} size={26} />
        <span className="weather-pill-body">
          <span className="weather-pill-top">
            <span className="weather-cond">{weather.condition}</span>
            <strong className="num weather-temp">{`${tempRounded} °C`}</strong>
          </span>
          <span className="weather-pill-sub num">
            {`Wind: ${windRounded} km/h · Humidity: ${weather.humidity_pct}%`}
          </span>
        </span>
      </button>

      {open && (
        <div
          id={popoverId}
          role="region"
          aria-label={`${weather.location} weather forecast`}
          className="weather-popover"
          onPointerEnter={clearTimer}
          onPointerLeave={(e) => {
            if (e.pointerType !== 'mouse') return;
            scheduleClose();
          }}
        >
          <div className="weather-pop-top">
            <div className="weather-pop-now">
              <div className="weather-pop-main">
                <WeatherIcon icon={weather.icon} size={32} />
                <span className="num weather-pop-temp">
                  {tempRounded}
                  <small>°C</small>
                </span>
              </div>
              <div className="weather-pop-range">
                <span className="muted small">Today</span>
                <strong className="num">{`${minRounded} ~ ${maxRounded} °C`}</strong>
              </div>
            </div>

            <div className="weather-pop-grid">
              <div>
                <span className="weather-pop-lbl">Sunrise</span>
                <strong className="num">{weather.sunrise}</strong>
              </div>
              <div>
                <span className="weather-pop-lbl">Sunset</span>
                <strong className="num">{weather.sunset}</strong>
              </div>
              <div>
                <span className="weather-pop-lbl">Wind Speed</span>
                <strong className="num">{`${windRounded} km/h`}</strong>
              </div>
              <div>
                <span className="weather-pop-lbl">Humidity</span>
                <strong className="num">{`${weather.humidity_pct}%`}</strong>
              </div>
            </div>
          </div>

          {weather.forecasts.length > 0 && (
            <div className="weather-pop-days">
              {weather.forecasts.slice(0, 4).map((day) => (
                <div key={day.date} className="weather-pop-day">
                  <WeatherIcon icon={day.icon} size={24} />
                  <span className="weather-pop-day-name">{day.day_label}</span>
                  <strong className="num weather-pop-day-temp">
                    {`${Math.round(day.temp_min_c)} ~ ${Math.round(day.temp_max_c)}°C`}
                  </strong>
                </div>
              ))}
            </div>
          )}

          <div className="weather-pop-foot">
            <span>{`${weather.location} · Verified via ${weather.source}`}</span>
            {weather.ghi_wm2 != null && (
              <span className="num">{`GHI ${Math.round(weather.ghi_wm2)} W/m²`}</span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
