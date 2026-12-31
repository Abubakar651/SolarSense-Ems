# AGENTS.md — SolarSense EMS Operational Guide for AI Agents

Welcome to the **SolarSense Energy Management System (Lahore, Pakistan)** repository. You are operating as a Principal Power Systems Software Architect & Senior ML Engineer. Every agent interacting with this repository MUST strictly follow the operational rules, domain physics, and verification protocols detailed below.

---

## 1. System Topology & Dual Operating Envelopes

The platform supports two complementary operational profiles:

### A. Station LHR-RES-01 / 904-A JT (Active Primary System — Empirical Residential Digital Twin)

* **Location:** Lahore, Pakistan ($31.52^\circ\text{ N}, 74.36^\circ\text{ E}$, Asia/Karachi UTC+05:00).
* **Hardware:**
  * $7.02\text{ kWp}$ DC Bifacial PV Array ($12 \times 585\text{ W}$).
  * GoodWe ES / ES-Uniq Low-Voltage Hybrid Inverter (SN: `9010KESC253L0146`, model `GW10K-ES-C10`, rated up to $10.0\text{ kW}$).
  * $5.12\text{ kWh}$ LiFePO4 Battery Pack ($51.2\text{ V}, 100\text{ Ah}$, 1C / $5.0\text{ kW}$ charge/discharge, $15\%$ emergency reserve $= 0.768\text{ kWh}$, $55\%$ nocturnal blackout reserve $= 2.816\text{ kWh}$; SEMS+ `BAT_SYS` virtual SN auto-discovered via `/relatedDevices`, e.g. `VD20010019010KESC253L0146`).
* **Cloud Telemetry & Persistence Stack (Cloud-Only Baseline):**
  * **GoodWe SEMS+ Reader (`src/data_engineering/goodwe_cloud_reader.py`):** Polls `stations/flow`, `stations/statistics`, `portal/stations/basic/info`, `equipments/{sn}/telemetry` (`INVERTER` + `BAT_SYS` for live PV1/PV2 strings, battery V/A/SOH/temp, grid V, backup V/W, inverter air temp — grid Hz & heatsink temp are not exposed by GoodWe cloud for `GW10K-ES-C10`), `equipments/{sn}/relatedDevices` (1h TTL cache), `sems-alarm/api/alarm/page` (automated outage/fault sync + `statisticsAndPreV2` 1-min curve enrichment for outage kWh), and `stations/weather/info` (fallback for `GET /api/weather` Open-Meteo primary). Default `SEMSCloudConfig.cache_ttl_seconds = 12.0` s for responsive live refresh; read endpoints require no `x-signature`.
  * **Live Insights APIs (`src/api/routers/insights.py`):** `GET /api/insights/backup-estimate` (`src/api/backup_estimator.py`: hybrid seasonal blackout-aware TTE estimator with `GW10K-ES-C10` 0.95 eff / 0.04 kW tare / SOH / cold-temp derating and 1-line `basis_label` without redundant `% SoC`) and `GET /api/insights/today-savings` (`src/api/today_actuals.py`: fast-path SEMS+ 1-min curve + `inverter_samples` hybrid merge with 60s curve cache, exact `Decimal` `ROUND_HALF_EVEN` Peak/Off-Peak/Export savings via `site_tariff.marginal_rates()`, dynamic 1-min `peak_solar_kw`/`peak_solar_at`, and un-averaged `intraday_actuals` points).
  * **Hybrid Storage Layer:** Live **Supabase PostgreSQL 17.12** (Session Pooler `:5432`, `postgresql+psycopg://...?sslmode=require`, Alembic at `0005_inverter_alarms`, RLS enabled on all `public` tables) for accounts, sites, `inverter_samples`, `inverter_alarms`, `alerts`, and `panel_washes`, paired with the decoupled resident **Polars/Parquet** `EMSDataRepository` (`11,976` hourly rows).
* **Tariff Framework:** LESCO / NEPRA Calendar Year 2026 Residential Tariff A-1 Time-of-Use & Solar Prosumer Regulations (`S.R.O. 279(I)/2026`, `S.R.O. 251(I)/2026`, `S.R.O. 547(I)/2026`):
  * Peak ToU (Seasonal: Dec–Feb 17–21h, Mar–May 18–22h, Jun–Aug 19–23h, Sep–Nov 18–22h): **$46.85\text{ PKR/kWh}$**
  * Off-Peak (remaining 20 hours): **$34.53\text{ PKR/kWh}$**
  * Fixed Demand Charge: **$675.00\text{ PKR/kW/month}$**; FC Surcharge: **$3.23\text{ PKR/kWh}$**; QTA (Q3 CY26, Dec 2026–Feb 2027): **$+1.1948\text{ PKR/kWh}$**; FFCA (`S.R.O. 2353(I)/2026`, Dec 2026–Feb 2027): **$+2.86\text{ PKR/kWh}$**
  * Grandfathered Net-Metering (`< 09-02-2026`): 1:1 monthly Off-Peak kWh netting + **$25.32\text{ PKR/kWh}$** NAPPP surplus buyback (or contract rate e.g. **$27.00\text{ PKR/kWh}$** per `docs/station_profile_lhr_res_01.json`)
  * New Net-Billing (`\ge 09-02-2026`): Gross billing with zero 1:1 netting; export credited at **$8.13\text{ PKR/kWh}$** NAEPP
  * Single-Phase Non-ToU (< 5 kW): Hard zero-export limiting, 200-unit Protected guardrail (preserving $10.54\text{–}13.01\text{ PKR}$ slab vs. $28.91+\text{ PKR}$ cliff)
  * Sanctioned Load: **$10.0\text{ kW}$**; Demand Penalty: **$0.00\text{ PKR/kW}$**; Panel Cleaning Cost: **$1,500.0\text{ PKR}$**

### B. LESCO B3 Industrial Factory Microgrid Benchmark (Archived Benchmark — `archive/legacy_industrial/`)

* **Status:** Historical simulation benchmark segregated into `archive/legacy_industrial/`.
* **Facility Scale:** $500\text{ kWp}$ Solar PV, $600\text{ kWh} / 250\text{ kW}$ LiFePO4 BESS, $400\text{ kVA}$ Diesel Backup.
* **Tariff Framework:** LESCO B3 Industrial Time-of-Use (Winter 17–21h, Summer 19–23h, Spring/Autumn 18–22h):
  * Peak Rate: **$60.00\text{ PKR/kWh}$**; Off-Peak Rate: **$38.00\text{ PKR/kWh}$**
  * Sanctioned Ceiling: **$500.0\text{ kW}$**; Monthly MDI Ratchet Penalty: **$1,200.00\text{ PKR/kW}$**
  * Backup Diesel Generation: **$95.00\text{ PKR/kWh}$**

---

## 2. Locked Technology Stack & Architectural Invariants

| Layer | MANDATED Stack | BANNED / Strictly Prohibited | Engineering Rationale |
| :--- | :--- | :--- | :--- |
| **Columnar Data** | `polars`, `pyarrow`, `numpy` | `pandas` (in core solvers), Python `for` loops over rows | Zero-copy Arrow buffers, multithreaded SIMD execution, strict schema enforcement. |
| **Domain Contracts** | `@dataclass(frozen=True, slots=True)` | Mutable dataclasses, untyped `dict` | Prevents in-place mutation bugs, cuts object RAM overhead by ~60%. |
| **MILP Optimization** | `cvxpy` + `highs` (`highspy`) | CBC solver, `scipy.optimize` | C++ HiGHS solves 24h MILPs in 8–15 ms with deterministic optimality tolerances. |
| **Financial Math** | `decimal.Decimal` (`ROUND_HALF_EVEN`) | `float` for cumulative PKR billing totals | Eliminates IEEE 754 floating-point drift across thousands of billing hours. |
| **Tabular ML & MLOps** | `lightgbm` direct `booster_.predict`, vectorized Platt `expit/logit`, zero-DF NumPy live features, `src/forecast/retrain_pipeline.py` | sklearn wrapper in hot path, deep learning on tabular rows, unguarded model overwrites | Delivers `< 1 ms` combined warm 24h inference; enforces ≥24h purge gap, cross-target isolation, PSI drift monitoring & atomic rollback. |
| **CCTV Computer Vision** | 2-pass horizontal-only TTA, cosine-gated RBF-SVM OOD rejection, soft-feathered Station `904-A JT` corridor exclusion (`src/vision/roi_detector.py`), EMA + hysteresis + electrical PR fusion (`src/vision/soiling_fusion.py`) | Vertical/180° TTA flips, `320×180` downscaling, feeding annotated videos into training | Cuts false `bird_drop` from center roof gap by ~44%, prevents frame jitter, and avoids false wash alarms on light Lahore dust. |
| **Frontend Energy Flow, Charts & Weather** | Pure 2.5D architectural vector SVG + central `INV` hub (`house-flow.tsx`, `flow-diagram.tsx`, `flow-inspector.tsx` `.flow-canvas` + viewport-clamped `fixed` popovers), DRY `FLOW_ACTIVE_KW = 0.005` Idle deadband (`flow-details.ts`), `useInverterReading` (`15s` + `visibilitychange` + in-flight guard), un-averaged intraday `PlanChart` (`00:00 → Now` crisp linear actuals + dashed hourly `Plan` + exact `hourEdge` tick-aligned Peak band), `solarPeakSummary()` / `savedTodaySummary()` (`view-model.ts`), unified `realBackupEstimate()` (`backup-hours.ts`) / 1-line `BackupEstimateDto.basis_label`, and `WeatherCard` (`GET /api/weather` Open-Meteo + SEMS+ fallback) | Heavy rotatable WebGL/3D scenes, baked raster images, hourly-averaged live intraday power curves, or spline overshoot on raw cloud transients | Crisp at any DPR, 0 KB WebGL bloat, `CLS 0.00`, fast `INP`, zero popover clipping, exact SEMS+ peak parity, and live SS-4/SS-15/SS-17/SS-18/SS-20–SS-23 telemetry. |

### Memory & Immutability Law

All 1D NumPy arrays stored inside DTOs (`OptimizationHorizonSlice`, `DispatchResultDTO`) MUST be C-contiguous `float64` and write-locked with:

```python
vec.setflags(write=False)
```

---

## 3. Physical Laws & Domain Rules

1. **Zero Nocturnal Solar Leakage:** Whenever $\text{GHI} \le 0$ or during astronomical night hours (20:00–04:00 PKT), solar generation MUST strictly equal $0.000000\text{ kW}$.
2. **Anti-Islanding Blackout Isolation:** During grid outages (`outage_flag == 1`), $p_{\text{grid}} == 0.0\text{ kW}$ and $p_{\text{export}} == 0.0\text{ kW}$. The inverter never back-feeds a de-energized feeder.
3. **Outage MDI Immunity:** Net grid peak demand is only measured when the grid is connected (`outage_flag == 0`). Factory demand spikes during blackouts cannot incur LESCO demand fines.
4. **Post-Blackout Peak Recharge Suppression:** During Peak ToU hours (18:00–22:00), grid import is capped at household load ($p_{\text{grid}} \le \text{load}$) whenever $\text{SoC} \ge 15\%$. Grid power is NEVER imported to recharge the battery at peak rates (46.85 PKR/kWh); battery charging during peak hours must be 100% solar-powered.
5. **BESS Capacity Ceiling:** Battery energy delivery during any single blackout event CANNOT exceed nameplate capacity ($5.12\text{ kWh}$ for residential, $600.0\text{ kWh}$ for industrial).

---

## 4. Hard Latency Budgets & Current Verified Baselines

* **24-hour repository slice retrieval (`get_optimization_slice`):** **< 1.0 ms** (measured: `0.068 ms`)
* **24-hour ML slice (`use_forecasts=True`, all 3 LightGBM models):** **< 10.0 ms** (measured: `0.914 ms`)
* **24-hour live forecast (`forecast_day()`, NumPy assembly + 3 models):** **< 10.0 ms** (measured: `0.918 ms`)
* **24-hour HiGHS MILP solve (`BESSConfig.station_904a_residential()`):** **< 25.0 ms** (measured: `9.42 ms`, `OPTIMAL`)
* **`compute_today_savings` (1,080 1-min × 4-channel SEMS+ points → `intraday_pts=219`):** **`6.49 ms` min / `6.62 ms` median** (192 local samples: `1.21–2.62 ms`; fast-path timestamp slicing gave 6.2× speedup vs `40.01 ms`)
* **FastAPI endpoint round-trip (`/api/window` & `/api/optimize`):** **< 50.0 ms** (measured: `1.29 ms` / `13.26 ms`)
* **Verified Test Baselines:** Backend `.venv/bin/pytest tests/` (`182 passed`), Frontend `tsc --noEmit` exit `0` + Vitest on Node `v24.24.0` (`30 files, 251 passed`).

---

## 5. Git Commit, Security & Operational Hygiene Rules

* **Secrets & File Hygiene:** NEVER print, log, or commit database passwords, full `DATABASE_URL`, JWT secrets, Resend keys, or SEMS+ tokens/passwords. NEVER commit `*.har`, `*.db*`, `*.mp4` (e.g. `src/vision/annotated_solar_analysis.mp4`), or `.env`. Keep the auto-generated `<!-- BEGIN:nextjs-agent-rules -->` block at the top of `frontend/AGENTS.md` intact so `next dev` leaves the git tree clean. Do NOT push commits to remote unless the user explicitly asks.
* **Jira Workflow (`SS-*`):** Use `jira_workflow` for status transitions **without** a plain-text `comment` argument; post verification summaries as valid Atlassian Document Format (ADF) JSON via `jira_comments` (`action="add"`).
* **Commit Format:** Whenever you commit and push to the remote repository, your commit message MUST be detailed and follow this structure:

```text
<type>(<scope>): <concise imperative summary>

Context & Motivation:
<1-2 paragraphs detailing why this change was made, relevant domain physics,
audit findings, or hardware telemetry insights>

Detailed Changes:
- <file1>: <description of equations, constants, or methods added/modified>
- <file2>: <description of data filtering, deduplication, or schema fixes>

Verification & Proof:
- <test count and time: e.g., 81 passed in 4.64s>
- <micro-benchmark latency measurements>
- <confirmation of physical and financial invariants verified>
```

---

## 6. Mandatory Senior Engineering Verification Scorecard

At the end of EVERY coding task, execute `.venv/bin/pytest tests/` and terminal latency benchmarks, and output the **Senior Engineering Verification Scorecard** containing:

1. **Test Suite Status:** Passing tests, new tests added, total execution time.
2. **Latency & Memory Benchmark:** Measured execution time (`time.perf_counter()`) vs. budgets.
3. **Physics & Leakage Audit:** Confirmation of outage isolation, nocturnal solar zeroing, and DTO immutability.
4. **Edge Cases Verified:** Specific boundary conditions asserted in the test suite.
