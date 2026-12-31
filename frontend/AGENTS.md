<!-- BEGIN:nextjs-agent-rules -->

## This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

# SolarSense Frontend Engineering Rules

See the repository root [AGENTS.md](../AGENTS.md) for system topology, LESCO CY 2026 tariffs, backend latency budgets, Git commit format, and Jira workflow rules.

## Runtime & Test Tooling

* **Framework:** Next.js App Router, strict TypeScript, Tailwind CSS, Zustand, TanStack Query.
* **Typecheck & Tests:** Run `npx tsc --noEmit` and `npm test` (Vitest) using **Node 24** (e.g. `export PATH="/home/bakar/.nvm/versions/node/v24.24.0/bin:$PATH"`). System default Node `v20.20.2` fails inside Vitest worker startup with `undici@8`.
* **Never remove** the `<!-- BEGIN:nextjs-agent-rules -->` header above; `next dev` regenerates it automatically.

## DRY Single Sources of Truth

Reuse shared helpers and DTOs instead of duplicating thresholds, formatting, or polling logic across routes:

* **`FLOW_ACTIVE_KW` (`src/components/charts/flow-details.ts`):** `0.005 kW` (5 W) deadband shared by `HouseFlow`, `FlowDiagram`, `FlowStage` `aria-label`s (`flow-inspector.tsx`), and `view-model.ts` (`flowSummary`, `batterySub`). Values below 5 W render as `Idle` with muted conduits.
* **`realBackupEstimate()` (`src/lib/backup-hours.ts`) & `BackupEstimateDto.basis_label`:** Shared across `/dashboard` and `/outage`. Keep the Backup KPI subtitle on **1 crisp line** without redundant `% SoC` (Card 3 displays live SoC).
* **`solarPeakSummary()` & `savedTodaySummary()` (`src/features/dashboard/view-model.ts`):** Single source of truth for dynamic 1-min peak PV (falls back to `Forecast peak` pre-sunrise, offline, or on sample data) and live so-far ToU savings with `Projected EOD PKR ...` subtitle.
* **`useInverterReading()` (`src/features/dashboard/use-inverter-reading.ts`):** `15 s` polling while visible, immediate refresh on `visibilitychange`, and an in-flight guard to prevent overlapping requests. Show `Updated HH:MM` in the `EnergyFlowCard` header when live.
* **`PlanChart` (`src/components/charts/plan-chart.tsx`, `plan-chart-svg.tsx`):** Reused across `/dashboard`, `/plan`, and the landing hero.

## Charting, Layout & Accessibility Invariants

* **Un-averaged live intraday curve (`00:00 → Now`):** Never plot hourly averages for live dashboard power curves. Pass `intraday` (`TodayIntradayPointDto[]`: 5-min cadence + exact 1-min PV peak, load peak, first, and latest `Now` point) so `PlanChart` draws crisp linear SVG segments (`polylinePath` / `polylineArea`, zero spline overshoot) matching GoodWe SEMS+ and `/energy`'s `PowerCurveChart`.
* **Seamless forecast handoff (`Now → 23:00`):** Bridge the last live intraday point into dashed hourly `Plan` curves (`strokeDasharray="5 4"`).
* **Exact Peak band alignment:** Render X-axis hour ticks at `hourEdge(hour)` (not centered `x(hour)`) so the shaded Peak band aligns strictly to seasonal hour ticks (`17:00–21:00` Winter, `18:00–22:00` Spring/Autumn, `19:00–23:00` Summer).
* **Legend & readout clarity:** Distinct `Solar`, `Solar used`, `Home load`, `Battery %`, `Peak`, and dashed `Plan` labels; prefix tooltip/readout with `Actual · HH:MM` vs `Plan · HH:00` and include the exact dynamic 1-min peak dot on the curve.
* **Energy Flow & UI polish:** Pure 2.5D architectural vector SVG (no WebGL or baked raster images), `.flow-canvas` + viewport-clamped `fixed` popovers, `white-space: nowrap` on inline attention list action links (`.list p a`), inspectable `Partial history` tooltip button, and high-contrast CCTV `Panel health` (`.cctv-health-link`) / `Inspect frame now` (`.cctv-inspect-btn`) controls.

## Verification Baseline

* **TypeScript & Tests:** `tsc --noEmit` exit `0`, Vitest **`30 files / 251 passed`**.
* **Live Browser Check:** Verify `http://localhost:3000/dashboard` (`200 OK`, `0` console errors, `0` React hydration warnings), exact SEMS+ parity across the `Solar now` KPI subtitle, Energy Flow `Solar` popover, and `Today` chart peak dot/readout.
