# DataScope experiment report

Generated 2026-11-30 12:09.

## Experiment A - engine performance

Machine: 16 logical CPUs, 15.6 GB RAM, Windows-11-10.0.26200-SP0, versions {'duckdb': '2.0.1', 'pandas': '3.1.1', 'polars': '2.2.0', 'pyarrow': '26.0.1'}. Thread budget 16 for every engine. Fresh process per cell; load and query timed separately; cold = first query, warm = median (IQR) of 5 further runs. Memory = peak RSS (5 ms polling) above baseline.

- dataset 1,000,000 rows: real data, 1,000,000 distinct rows

- dataset 10,000,000 rows: real data, 10,000,000 distinct rows

- dataset 40,000,000 rows: real data, 40,000,000 distinct rows

**Q1_hourly_demand** - Group by pickup hour: trips, average fare

| rows | engine | load s | cold s | warm median s | warm IQR | peak RSS MB | same result | error |
|---|---|---|---|---|---|---|---|---|
| 1,000,000 | pandas | 0.1296 | 0.031 | 0.0174 | [0.0173, 0.0177] | 125.5 | yes |  |
| 1,000,000 | polars | 0.0675 | 0.0262 | 0.0022 | [0.002, 0.0023] | 78.4 | yes |  |
| 1,000,000 | duckdb | 0.046 | 0.012 | 0.0015 | [0.0014, 0.0016] | 73.0 | yes |  |
| 1,000,000 | postgres | 2.04 | 0.0748 | 0.0352 | [0.0351, 0.0352] |  | yes |  |
| 10,000,000 | pandas | 0.3889 | 0.2183 | 0.1494 | [0.1494, 0.1546] | 988.1 | yes |  |
| 10,000,000 | polars | 0.1746 | 0.0372 | 0.0096 | [0.0096, 0.0104] | 488.6 | yes |  |
| 10,000,000 | duckdb | 0.1432 | 0.0241 | 0.0053 | [0.0051, 0.0053] | 509.1 | yes |  |
| 10,000,000 | postgres | 18.88 | 0.367 | 0.2382 | [0.2338, 0.2605] |  | yes |  |
| 40,000,000 | pandas | 3.5038 | 0.6403 | 0.5689 | [0.5457, 0.5867] | 2525.7 | yes |  |
| 40,000,000 | polars | 0.5209 | 0.0584 | 0.0338 | [0.0334, 0.0351] | 1747.4 | yes |  |
| 40,000,000 | duckdb | 0.4236 | 0.0342 | 0.0176 | [0.017, 0.0183] | 1770.0 | yes |  |
| 40,000,000 | postgres | 110.01 | 4.0668 | 0.777 | [0.745, 0.785] |  | yes |  |

**Q2_filter_topn** - Filter distance > 2 and card payments, tip rate by zone, top 20

| rows | engine | load s | cold s | warm median s | warm IQR | peak RSS MB | same result | error |
|---|---|---|---|---|---|---|---|---|
| 1,000,000 | pandas | 0.1448 | 0.0583 | 0.0272 | [0.0271, 0.0287] | 130.9 | yes |  |
| 1,000,000 | polars | 0.0753 | 0.0511 | 0.0046 | [0.0043, 0.0046] | 97.9 | yes |  |
| 1,000,000 | duckdb | 0.047 | 0.0169 | 0.0031 | [0.0029, 0.0032] | 77.3 | yes |  |
| 1,000,000 | postgres | 2.04 | 0.0482 | 0.0241 | [0.0238, 0.0248] |  | yes |  |
| 10,000,000 | pandas | 0.2327 | 0.201 | 0.1852 | [0.1742, 0.1916] | 1035.7 | yes |  |
| 10,000,000 | polars | 0.1134 | 0.0685 | 0.0234 | [0.0233, 0.0241] | 559.7 | yes |  |
| 10,000,000 | duckdb | 0.1542 | 0.0363 | 0.0138 | [0.0136, 0.0152] | 507.0 | yes |  |
| 10,000,000 | postgres | 18.88 | 0.2218 | 0.1749 | [0.1715, 0.1772] |  | yes |  |
| 40,000,000 | pandas | 2.6659 | 1.0592 | 0.6071 | [0.6033, 0.6587] | 2319.8 | yes |  |
| 40,000,000 | polars | 0.4785 | 0.1218 | 0.0767 | [0.0761, 0.0772] | 1833.7 | yes |  |
| 40,000,000 | duckdb | 0.3904 | 0.0706 | 0.0443 | [0.042, 0.0448] | 1778.6 | yes |  |
| 40,000,000 | postgres | 110.01 | 0.7925 | 0.5353 | [0.5295, 0.5453] |  | yes |  |

**Q3_join_agg** - Join zones, revenue and trips by borough x hour

| rows | engine | load s | cold s | warm median s | warm IQR | peak RSS MB | same result | error |
|---|---|---|---|---|---|---|---|---|
| 1,000,000 | pandas | 0.1393 | 0.1171 | 0.0748 | [0.0746, 0.0761] | 180.8 | yes |  |
| 1,000,000 | polars | 0.0684 | 0.047 | 0.0077 | [0.0071, 0.0078] | 184.7 | yes |  |
| 1,000,000 | duckdb | 0.0443 | 0.0238 | 0.0076 | [0.0072, 0.0078] | 82.7 | yes |  |
| 1,000,000 | postgres | 2.04 | 0.0578 | 0.0543 | [0.0512, 0.0564] |  | yes |  |
| 10,000,000 | pandas | 0.1487 | 0.7653 | 0.6847 | [0.6659, 0.6992] | 1549.3 | yes |  |
| 10,000,000 | polars | 0.1163 | 0.1008 | 0.0572 | [0.0569, 0.0573] | 757.3 | yes |  |
| 10,000,000 | duckdb | 0.1358 | 0.0386 | 0.0283 | [0.0273, 0.0284] | 479.9 | yes |  |
| 10,000,000 | postgres | 18.88 | 0.4808 | 0.447 | [0.4315, 0.4507] |  | yes |  |
| 40,000,000 | pandas | 0.9627 | 4.2361 | 2.8822 | [2.7875, 2.8852] | 4105.6 | yes |  |
| 40,000,000 | polars | 0.4704 | 0.2464 | 0.2043 | [0.2035, 0.2045] | 1978.3 | yes |  |
| 40,000,000 | duckdb | 0.3914 | 0.106 | 0.0778 | [0.0766, 0.0901] | 1775.1 | yes |  |
| 40,000,000 | postgres | 110.01 | 1.8783 | 1.5113 | [1.4382, 1.514] |  | yes |  |

**Q4_window_rank** - Revenue per zone, rank within borough (window), top 3 each

| rows | engine | load s | cold s | warm median s | warm IQR | peak RSS MB | same result | error |
|---|---|---|---|---|---|---|---|---|
| 1,000,000 | pandas | 0.0483 | 0.0207 | 0.0129 | [0.0121, 0.013] | 121.7 | yes |  |
| 1,000,000 | polars | 0.0113 | 0.0438 | 0.0036 | [0.0032, 0.0037] | 92.3 | yes |  |
| 1,000,000 | duckdb | 0.0454 | 0.0179 | 0.0039 | [0.0038, 0.0039] | 74.8 | yes |  |
| 1,000,000 | postgres | 2.04 | 0.0614 | 0.0358 | [0.0351, 0.0373] |  | yes |  |
| 10,000,000 | pandas | 0.2065 | 0.129 | 0.1142 | [0.1131, 0.1158] | 994.8 | yes |  |
| 10,000,000 | polars | 0.058 | 0.0457 | 0.0134 | [0.0131, 0.0135] | 525.2 | yes |  |
| 10,000,000 | duckdb | 0.1311 | 0.021 | 0.0104 | [0.0103, 0.0108] | 508.9 | yes |  |
| 10,000,000 | postgres | 18.88 | 0.2665 | 0.2217 | [0.2146, 0.223] |  | yes |  |
| 40,000,000 | pandas | 0.6812 | 1.0228 | 0.3941 | [0.3905, 0.401] | 3479.4 | yes |  |
| 40,000,000 | polars | 0.4763 | 0.1069 | 0.0414 | [0.0412, 0.0426] | 1778.2 | yes |  |
| 40,000,000 | duckdb | 0.4578 | 0.0453 | 0.0291 | [0.0285, 0.0293] | 1785.6 | yes |  |
| 40,000,000 | postgres | 110.01 | 0.9342 | 0.7148 | [0.7132, 0.7152] |  | yes |  |

## Experiment B - SQL optimisation (10,000,000 rows, DuckDB threads=16)

### B1 File format: CSV vs Parquet

Parquet is columnar and compressed: a 1-column query reads one column chunk instead of parsing every byte.

File sizes: CSV 921.0 MB, Parquet (zstd) 146.7 MB

| query | variant | median ms | row groups read | files read | data read | consistent |
|---|---|---|---|---|---|---|
| narrow: avg(fare_amount) | CSV | 445.91 |  |  |  |  |
| narrow: avg(fare_amount) | Parquet | 12.9 |  |  |  |  |
| wide: join + group by | CSV | 514.39 |  |  |  |  |
| wide: join + group by | Parquet | 55.61 |  |  |  |  |

### B2 Data layout: zone maps and partition pruning

Parquet row groups store min/max per column. When the file is sorted by the filter column, DuckDB skips row groups whose range cannot match; Hive partitions skip whole files by directory name. Too-fine partitions (one file per day) add per-file overhead that can outweigh the pruning.

| query | variant | median ms | row groups read | files read | data read | consistent |
|---|---|---|---|---|---|---|
| 1-day filter | unsorted file | 49.48 | 82 / 82 |  | 107.2 MB | True |
| 1-day filter | sorted by pickup_at | 7.15 | 2 / 82 |  | 1.5 MB | True |
| 1-day filter | Hive by month, sorted | 6.69 | 6 / 30 | 1 / 3 | 3.9 MB | True |
| 1-day filter | Hive by day | 23.7 | 2 / 2 | 1 / 83 |  | True |
| 30-day filter | unsorted file | 45.87 | 82 / 82 |  | 110.3 MB | True |
| 30-day filter | sorted by pickup_at | 14.65 | 30 / 82 |  | 19.2 MB | True |
| 30-day filter | Hive by month, sorted | 13.58 | 34 / 59 | 2 / 3 | 21.8 MB | True |
| 30-day filter | Hive by day | 28.46 | 47 / 47 | 30 / 83 | 6.7 MB | True |

### B3 Join strategy: join-then-aggregate vs aggregate-then-join

Pre-aggregating the fact table to ~265 zone rows before the join shrinks the hash-join probe side from N rows to 265. DuckDB's optimiser may already push some of this; the plans show what it did.

| query | variant | median ms | row groups read | files read | data read | consistent |
|---|---|---|---|---|---|---|
| revenue by borough | join then aggregate | 26.59 |  |  |  | True |
| revenue by borough | aggregate then join | 23.03 |  |  |  | True |

### B4 Indexes: point lookups and range scans

Analytical engines rarely need indexes for scans (zone maps do that job) but point lookups benefit. PostgreSQL row-store results, when enabled, show the B-tree effect on range queries.

| query | variant | median ms | row groups read | files read | data read | consistent |
|---|---|---|---|---|---|---|
| point lookup by trip_id (avg of 500) | DuckDB, no index | 3.812 |  |  |  |  |
| point lookup by trip_id (avg of 500) | DuckDB, ART index | 0.609 |  |  |  |  |
| 1-day range on pickup_at | PostgreSQL, no index | 362.51 |  |  |  |  |
| 1-day range on pickup_at | PostgreSQL, B-tree | 9.42 |  |  |  |  |
| point lookup by trip_id (avg of 200) | PostgreSQL, no index | 82.791 |  |  |  |  |
| point lookup by trip_id (avg of 200) | PostgreSQL, B-tree | 0.469 |  |  |  |  |

## Experiment C - Text-to-SQL ablation (1 runs per question)

TS = test-suite accuracy over database variants ts_full, ts_first_month, ts_last_two_months, ts_hash_sample; EX = single-DB execution accuracy; CI = cluster bootstrap over questions.

Provider(s): gemini; model(s): gemini-3.5-flash-lite.

| model | system | TS (primary) | 95% CI | TS lenient (post-hoc) | EX | EX-TS | VES | stability | latency s | LLM calls | SQL runs | in tok | out tok |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| gemini-3.5-flash-lite | agent | 90.0% | [82.9%, 95.8%] | 90.0% | 94.3% | 4.3% | 0.8926 | 1.0 | 20.6 | 4.9 | 3.27 | 9628 | 640 |
| gemini-3.5-flash-lite | agent_rag | 87.1% | [78.6%, 94.3%] | 87.1% | 91.4% | 4.3% | 0.8581 | 1.0 | 20.75 | 5.36 | 3.51 | 12076 | 653 |
| gemini-3.5-flash-lite | zero_shot | 82.9% | [74.3%, 91.4%] | 84.3% | 82.9% | 0.0% | 0.8472 | 1.0 | 2.7 | 1.0 | 0.0 | 587 | 100 |

| model | system | category | questions | TS | Wilson 95% CI | EX |
|---|---|---|---|---|---|---|
| gemini-3.5-flash-lite | agent | distractor | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | multi_join | 6 | 83.3% | [43.6%, 97.0%] | 83.3% |
| gemini-3.5-flash-lite | agent | multi_step_cte | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | multi_step_stats | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | relative_time | 8 | 62.5% | [30.6%, 86.3%] | 100.0% |
| gemini-3.5-flash-lite | agent | single_table | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | time_conditions | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | value_lookup | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent | weather_join | 8 | 75.0% | [40.9%, 92.8%] | 75.0% |
| gemini-3.5-flash-lite | agent | window_function | 6 | 83.3% | [43.6%, 97.0%] | 83.3% |
| gemini-3.5-flash-lite | agent_rag | distractor | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent_rag | multi_join | 6 | 83.3% | [43.6%, 97.0%] | 83.3% |
| gemini-3.5-flash-lite | agent_rag | multi_step_cte | 8 | 87.5% | [52.9%, 97.8%] | 87.5% |
| gemini-3.5-flash-lite | agent_rag | multi_step_stats | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent_rag | relative_time | 8 | 62.5% | [30.6%, 86.3%] | 100.0% |
| gemini-3.5-flash-lite | agent_rag | single_table | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent_rag | time_conditions | 6 | 83.3% | [43.6%, 97.0%] | 83.3% |
| gemini-3.5-flash-lite | agent_rag | value_lookup | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | agent_rag | weather_join | 8 | 62.5% | [30.6%, 86.3%] | 62.5% |
| gemini-3.5-flash-lite | agent_rag | window_function | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | zero_shot | distractor | 8 | 100.0% | [67.6%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | zero_shot | multi_join | 6 | 66.7% | [30.0%, 90.3%] | 66.7% |
| gemini-3.5-flash-lite | zero_shot | multi_step_cte | 8 | 75.0% | [40.9%, 92.8%] | 75.0% |
| gemini-3.5-flash-lite | zero_shot | multi_step_stats | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | zero_shot | relative_time | 8 | 87.5% | [52.9%, 97.8%] | 87.5% |
| gemini-3.5-flash-lite | zero_shot | single_table | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | zero_shot | time_conditions | 6 | 100.0% | [61.0%, 100.0%] | 100.0% |
| gemini-3.5-flash-lite | zero_shot | value_lookup | 8 | 62.5% | [30.6%, 86.3%] | 62.5% |
| gemini-3.5-flash-lite | zero_shot | weather_join | 8 | 62.5% | [30.6%, 86.3%] | 62.5% |
| gemini-3.5-flash-lite | zero_shot | window_function | 6 | 83.3% | [43.6%, 97.0%] | 83.3% |

### Sealed test - pre-registered comparisons (exact McNemar, Holm)

| A vs B | diff pp | A right / B wrong | B right / A wrong | p | Holm p |
|---|---|---|---|---|---|
| agent vs zero_shot | 7.1 | 8 | 3 | 0.2266 | 0.4532 |
| agent_rag vs agent | -2.9 | 3 | 5 | 0.7266 | 0.7266 |

**Exploratory, post-hoc backfill:** zero_shot_rag TS 92.9% (Wilson 84.3%-96.9%, 70 q); vs zero_shot +10.0 pp, 8:1, exact McNemar p = 0.0391 (uncorrected). _pre-frozen at freeze time (2026-11-30 10:40), dropped earlier for quota, backfilled post-hoc on 2026-11-30 with unchanged frozen hashes; exploratory, not in the Holm primary family._

## Anomaly detector validation - NAB nyc_taxi

| FDR q | recall | windows | precision | events | F1 |
|---|---|---|---|---|---|
| 0.001 | 1.0 | 5/5 | 0.667 | 24/36 | 0.8 |
| 0.01 | 1.0 | 5/5 | 0.408 | 20/49 | 0.58 |
| 0.05 | 1.0 | 5/5 | 0.306 | 22/72 | 0.468 |

_NAB labels are debatable (Wu & Keogh 2020): e.g. the marathon window coincides with the DST change; windows are wide. Treat precision/recall as indicative._

_Parameters: No parameter is fitted on the labels: FDR levels, the 8-week trailing baseline, min_weeks=3 and the 2 h event gap were fixed in advance; the dispersion alpha is estimated from the unlabelled series. The negative-binomial floor was added after a first NAB run (precision 0.10 without it), so these numbers are not an untouched hold-out._

## Experiment D - data-science analyses

### Anomalous demand by zone and hour

Data: **real**

**Question.** Which zones see abnormal demand spikes at particular hours?

**Method.** Hourly pickups per zone vs a robust baseline for the same zone and hour-of-week (median and MAD across weeks). z = (trips - median) / max(1.4826*MAD, sqrt(mu + alpha*mu^2)) with a robust negative-binomial dispersion alpha fitted on all cells; one-sided p from the normal tail. Because every zone x hour is a separate test, the Benjamini-Hochberg procedure controls the false discovery rate at q = 0.01. Validate the detector on labelled data with `python -m datascope nab`.

**Findings.**

- TriBeCa/Civic Center (Manhattan) at 2024-01-01 02:00: 142 trips vs ~1 expected (robust z = 138.0, q = 0.0e+00)
- Lower East Side (Manhattan) at 2025-01-01 03:00: 231 trips vs ~3 expected (robust z = 123.6, q = 0.0e+00)
- Gramercy (Manhattan) at 2024-01-01 02:00: 287 trips vs ~6 expected (robust z = 107.6, q = 0.0e+00)
- East Village (Manhattan) at 2024-01-01 03:00: 447 trips vs ~12 expected (robust z = 98.5, q = 0.0e+00)
- Gramercy (Manhattan) at 2024-01-01 03:00: 212 trips vs ~4 expected (robust z = 95.8, q = 0.0e+00)
- Without multiple-testing control (p < 0.05 per test) 19,997 zone-hours would be flagged - mostly false alarms expected from 985,132 simultaneous tests.

**Conclusion.** 3507 of 985,132 zone-hours are anomalous at FDR 1%; 39% fall between 17:00 and 23:59 and Manhattan has the most (2616).

> The baseline uses each zone's own history over all weeks and ignores weather and level shifts; on synthetic data with a planted rain effect and demand drop the remaining false positives are exactly such hours (precision 0.75 at recall 1.0 on 11M rows). A covariate-adjusted or trailing-window baseline is the next improvement.

> FDR control is only as good as the p-values: they assume the negative-binomial noise model fits.

```sql
WITH hourly AS (
    SELECT pu_zone_id, date_trunc('hour', pickup_at) AS hour_ts, count(*) AS trips
    FROM trips GROUP BY ALL
), busy AS (                -- zones with enough volume for a stable baseline
    SELECT pu_zone_id FROM hourly GROUP BY 1 HAVING sum(trips) >= 2000
), baseline AS (            -- robust baseline per zone x hour-of-week
    SELECT h.pu_zone_id, isodow(hour_ts) AS dow, hour(hour_ts) AS hr,
           median(trips) AS med, mad(trips) AS mad, count(*) AS weeks
    FROM hourly h JOIN busy USING (pu_zone_id) GROUP BY ALL
)
SELECT h.pu_zone_id, z.zone, z.borough, h.hour_ts, h.trips, b.med AS expected, b.mad, b.weeks
FROM hourly h
JOIN baseline b ON b.pu_zone_id = h.pu_zone_id AND b.dow = isodow(h.hour_ts) AND b.hr = hour(h.hour_ts)
JOIN zones z ON z.zone_id = h.pu_zone_id
WHERE b.weeks >= 3
```

### Does rain change taxi trips?

Data: **real**

**Question.** Is the number of completed taxi trips per hour significantly different when it rains?

**Method.** Hourly trips joined to hourly precipitation (rain >= 0.1 mm). OLS of log(trips) on a rain indicator with hour x weekday x (year-month) fixed effects, a NY public-holiday dummy and temperature; standard errors clustered by calendar day (rain hours within a day are not independent). exp(beta)-1 is the % effect. A second model splits light (< 2.5 mm/h) and heavy rain. The naive rain-vs-dry t-test is shown only to illustrate confounding.

**Findings.**

- Naive comparison: 4662 vs 4568 trips/hour (rain vs dry), p = 0.279 - confounded by when it rains.
- With hour x weekday x year-month fixed effects, holiday and temperature controls: rain changes trips by +3.1% (95% CI -0.9% to +7.4%, day-clustered SE), p = 0.129.
- Light rain +3.0% (p = 0.157), heavy rain +4.0% (p = 0.242).
- Short trips (< 2 mi) +5.6% [+1.0%, +10.4%] vs long trips -0.0% [-3.7%, +3.7%]. Difference (short - long) +0.055 log points [+0.036, +0.074], p = < 0.001: short trips rise significantly more, as Oleyaei-Motlagh & Vela (arXiv 1903.06619) find.
- Literature benchmark: Brodeur & Nield (2018, JEBO 152) report about +5% yellow-cab trips in rainy hours (+22% for Uber); +5% lies inside this estimate's 95% CI.

**Conclusion.** Total effect NOT robust across specifications: primary estimate +3.1% (95% CI -0.9% to +7.4%), CI includes 0 (2 of 6 specifications significant); consistent with Brodeur & Nield's +5% for yellow cabs. The composition shift toward short trips is robust: significant in all 6 specifications (primary +0.055 log points, p < 0.001).

> Completed trips = min(demand, supply). In rain, demand rises while some drivers stop earlier (taxi-driver labour-supply studies), so this estimates the effect on completed trips, not on latent demand.

> Weather comes from one point (Open-Meteo grid cell / Central Park); local showers are mismeasured, which biases the coefficient towards zero.

**Primary specification.** All available data, hour x weekday x year-month fixed effects + NY holiday + temperature, SEs clustered by day. Rationale: largest sample and the richest controls for seasonality. Note: this was designated after both the 6-month (+7.7%) and 12-month (+3.1%) results had been seen, so every specification run is reported in the table.

**All specifications run:**

| primary | window | fixed_effects | se | total_pct | total_p | short_minus_long | short_minus_long_p | hours | rain_hours | total_ci95_pct | short_minus_long_ci95 |
|---|---|---|---|---|---|---|---|---|---|---|---|
|  | 2023-24 season | hour x weekday x year-month + holiday + temperature | clustered by day | -0.03 | 0.9895 | 0.0531 | 0.0002 | 4391 | 674 | [-4.89, 5.08] | [0.0259, 0.0802] |
|  | 2023-24 season | hour x weekday + month | clustered by day | 0.45 | 0.8294 | 0.0551 | 0.0 | 4391 | 674 | [-3.59, 4.65] | [0.0296, 0.0806] |
|  | 2024-25 season | hour x weekday x year-month + holiday + temperature | clustered by day | 7.68 | 0.0193 | 0.0596 | 0.0 | 4367 | 484 | [1.22, 14.56] | [0.0342, 0.085] |
|  | 2024-25 season | hour x weekday + month | clustered by day | 7.36 | 0.0132 | 0.0423 | 0.0021 | 4367 | 484 | [1.52, 13.53] | [0.0156, 0.0691] |
| * | all data | hour x weekday x year-month + holiday + temperature | clustered by day | 3.14 | 0.1295 | 0.055 | 0.0 | 8758 | 1158 | [-0.91, 7.35] | [0.0358, 0.0741] |
|  | all data | hour x weekday + month | clustered by day | 3.32 | 0.0503 | 0.0508 | 0.0 | 8758 | 1158 | [-0.0, 6.76] | [0.0319, 0.0697] |

```sql
SELECT date_trunc('hour', t.pickup_at) AS hour_ts,
       count(*)                        AS trips,
       count(*) FILTER (WHERE t.trip_distance < 2)  AS short_trips,     -- < 2 miles
       count(*) FILTER (WHERE t.trip_distance >= 2) AS long_trips,
       any_value(w.precipitation_mm)   AS precipitation_mm,
       any_value(w.is_rain)            AS is_rain,
       any_value(w.temperature_c)      AS temperature_c
FROM trips t
JOIN weather_hourly w ON w.ts = date_trunc('hour', t.pickup_at)
GROUP BY 1
ORDER BY 1
```

### Highest-earning zones per active hour

Data: **real**

**Question.** Which pickup zones generate the most revenue per hour of activity?

**Method.** Revenue (total_amount) summed per zone and clock hour; revenue per active hour = revenue / hours with >= 1 pickup (>= 100 active hours required). 95% CIs from a day-level block bootstrap (hours within a day are correlated). #1 vs #2 compared with a paired t-test on daily mean hourly revenue.

**Findings.**

- #1 JFK Airport (Queens): $16,583/active hour, $82.49/trip over 1,758,587 trips
- #2 LaGuardia Airport (Queens): $10,553/active hour, $69.26/trip over 1,216,477 trips
- #3 Midtown Center (Manhattan): $5,482/active hour, $25.47/trip over 1,883,185 trips
- #4 Upper East Side South (Manhattan): $4,639/active hour, $20.95/trip over 1,931,377 trips
- #5 Times Sq/Theatre District (Manhattan): $4,496/active hour, $28.87/trip over 1,361,575 trips

**Conclusion.** JFK Airport earns the most per active hour; its lead over LaGuardia Airport is statistically significant (mean daily difference $6,005/h, paired p = < 0.001).

> Revenue per active hour rewards zones that are busy whenever they are active; it is not revenue per driver-hour (driver time between trips is not observed).

```sql
WITH zone_hour AS (
    SELECT pu_zone_id, date_trunc('hour', pickup_at) AS hour_ts,
           sum(total_amount) AS revenue, count(*) AS trips
    FROM trips GROUP BY ALL
)
SELECT z.zone, z.borough, zh.pu_zone_id,
       count(*)                       AS active_hours,
       sum(trips)                     AS trips,
       sum(revenue) / count(*)        AS revenue_per_active_hour,
       sum(revenue) / sum(trips)      AS revenue_per_trip,
       rank() OVER (ORDER BY sum(revenue) / count(*) DESC) AS rnk
FROM zone_hour zh JOIN zones z ON z.zone_id = zh.pu_zone_id
GROUP BY ALL
HAVING count(*) >= 100
ORDER BY revenue_per_active_hour DESC
LIMIT 15
```

### Is there a structural change in demand?

Data: **real**

**Question.** Does daily demand show a lasting level shift (not just weekly seasonality or holidays)?

**Method.** Year-over-year mode: daily trips compared with the same weekday 364 days earlier (100*log ratio), which removes weekly and annual seasonality; public holidays (on either date), the day after Thanksgiving and the 24 Dec - 1 Jan window are interpolated so they are not mistaken for regime changes. Change points by PELT (Killick, Fearnhead & Eckley 2012) with an L2 cost and a BIC-style penalty 3*sigma^2*log(n), sigma estimated robustly from deviations around a 7-day rolling median; a single-break CUSUM with a permutation test is a cross-check.

**Findings.**

- PELT finds 14 change point(s): 2024-10-08, 2024-11-04, 2024-11-11, 2024-11-18, 2024-11-25, 2024-12-02, 2024-12-13, 2024-12-20, 2024-12-28, 2025-01-04, 2025-01-13, 2025-02-09, 2025-02-16, 2025-03-04.
- Largest shift at 2024-11-25: year-over-year change +10.9% -> +12.1% (+1.2 points, Welch p = 0.580).
- Single-break CUSUM cross-check: 2025-01-13 (permutation p = 0.013).

**Conclusion.** No clear lasting level shift: the largest PELT break (2024-11-25, +1.2%) is not statistically significant (Welch p = 0.580).

> A detected break dates a change; it does not identify its cause. For a causal question use a design with a control group (see the congestion-pricing difference-in-differences).

```sql
SELECT pickup_date, count(*) AS trips, sum(total_amount) AS revenue, avg(trip_distance) AS avg_distance
FROM trips
GROUP BY 1
ORDER BY 1
```

### Congestion pricing: difference-in-differences

Data: **real**

**Question.** Did NYC congestion pricing (from 5 Jan 2025) change taxi pickups inside the toll zone relative to the rest of the city?

**Method.** Zone membership in the toll area is inferred from intrazonal trips (pickup zone = dropoff zone), which are charged if and only if the zone is inside the area: treated = intrazonal fee share >= 0.9, control <= 0.1 (>= 30 intrazonal trips). This captures geography rather than rider choices; the fee share of all pickups is reported only as a compliance (first-stage) check. Main estimate: zone + day fixed-effects DiD on log(1 + daily pickups), +/- {weeks} weeks around 5 Jan 2025, zones with >= 20 trips/day before the policy, weighted by pre-period volume, SEs clustered by zone. Robustness: DiD of log group totals with a weekly block bootstrap; the unweighted all-zone TWFE; a placebo with a fake start date inside the pre-period; a weekly event study.

**Findings.**

- 37 treated vs 132 control zones (7 ambiguous excluded); main sample 37 vs 71 zones with >= 20 trips/day.
- Compliance check: after 5 Jan 2025, 99% of pickups in treated zones and 31% in control zones carry the fee (control trips pay only when they enter the area).
- Main (weighted TWFE, wild cluster bootstrap): +2.7% [-5.4%, +11.1%], p = 0.544 (CR1 CI -4.6% to +10.6%).
- With zone-specific linear trends: -0.8% [-10.2%, +9.5%].
- Aggregate group totals: +2.3% [-0.7%, +5.4%].
- Unweighted TWFE over all 169 zones: -29.4% - dominated by many small outer-borough zones, shown to illustrate specification sensitivity.
- Placebo (fake start 2024-12-01, pre-period only): +2.5% [-1.0%, +6.1%] - passes (CI covers 0).
- Pre-period gap slope: +0.0031 log points/week

**Conclusion.** Volume-weighted zone x day DiD: pickups in the congestion zone changed by +2.7% relative to control zones (95% CI -5.4% to +11.1%), not statistically significant.

> Spillovers violate SUTVA: trips displaced from the zone may appear in control zones.

> The fee also raises taxi fares inside the zone, so this is the combined effect of less traffic and a higher price.

> The window spans the year-end holidays, when Manhattan and outer-borough demand move differently; a comparison with the same weeks one year earlier (triple difference) would remove that seasonality.

> Zone membership is inferred from fee records; verifying it against the official Congestion Relief Zone boundary intersected with the TLC taxi-zone shapefile would remove any residual doubt.

**Primary specification.** Volume-weighted TWFE on zones with >= 20 trips/day, wild cluster bootstrap inference. Rationale: weighting matches the city-level question (trips, not zones), the volume filter avoids log(1+small counts) noise, and few clusters call for a wild bootstrap. This specification was fixed before the zone-trend and wild-bootstrap rows were run.

**All specifications run:**

| primary | design | sample | weighting | trends | inference | pct | p_value | cr1_p_value | ci95_pct | cr1_ci95_pct |
|---|---|---|---|---|---|---|---|---|---|---|
| * | DiD | zones >= 20/day | pre-period volume | no | wild cluster bootstrap-t (rademacher, B=999, G=108) | 2.71 | 0.544 | 0.4764 | [-5.42, 11.12] | [-4.63, 10.6] |
|  | DiD | zones >= 20/day | pre-period volume | no | CR1 | 2.71 | 0.4764 |  | [-4.63, 10.6] |  |
|  | DiD | zones >= 20/day | pre-period volume | zone linear | CR1 | -0.82 | 0.8688 |  | [-10.15, 9.47] |  |
|  | DiD (group totals) | zones >= 20/day | implicit (totals) | no | weekly block bootstrap | 2.34 |  |  | [-0.71, 5.41] |  |
|  | DiD | all zones | none | no | CR1 | -29.44 | 0.0 |  | [-33.09, -25.59] |  |
|  | placebo DiD (fake date) | zones >= 20/day, pre-period | pre-period volume | no | CR1 | 2.49 | 0.1594 |  | [-0.98, 6.08] |  |

```sql
SELECT min(pickup_date) AS first_day, max(pickup_date) AS last_day,
       sum(CASE WHEN coalesce(cbd_congestion_fee, 0) > 0 THEN 1 ELSE 0 END) AS trips_with_fee
FROM trips
```

### Congestion pricing: triple difference (year over year)

Data: **real**

**Question.** Relative to the rest of the city AND to the same weeks one year earlier, did taxi pickups inside the toll zone change after 5 Jan 2025?

**Method.** Same treated/control zones as the DiD (toll-area membership from intrazonal fee records). Two windows of +/- 10 weeks: around 5 Jan 2025 and around the same weekday one year earlier (7 Jan 2024). Stacked zone x day panel with zone x year and date fixed effects; treated x post captures the seasonal toll-zone pattern shared by both years (e.g. the holidays), treated x post x policy-year is the triple difference. Zones with >= 20 trips/day before the policy, weighted by that volume, SEs clustered by zone. Robustness: aggregate log-total version on aligned event days with a weekly block bootstrap; placebo with a fake start 5 weeks earlier in both years.

**Findings.**

- 37 treated vs 71 control zones, two aligned 20-week windows.
- Shared seasonal pattern (treated x post, both years): -1.2% - the year-end holidays move the toll zone differently from the outer boroughs in BOTH years; this is what made a single-year DiD fragile.
- Triple difference (weighted TWFE, wild cluster bootstrap): +4.0% [+0.5%, +7.5%], p = 0.048 (CR1 CI +0.8% to +7.2%).
- With zone x year linear trends (robustness, not the primary specification): -2.7% [-7.3%, +2.0%].
- Aggregate version: +1.2% [-3.0%, +5.5%].
- Placebo (fake start 5 weeks earlier in both years): +6.3% [+0.2%, +12.8%] - FAILS.

**Conclusion.** Not identifiable: the year-over-year placebo finds a spurious pre-policy 'effect'. For transparency the estimate is +4.0% (95% CI +0.5% to +7.5%).

> Assumes the toll-zone vs control seasonal gap would have repeated from 2023-24 to 2024-25 without the policy; other changes between the two winters (e.g. tourism recovery, FHV competition) are not separated.

> Spillovers into control zones and the higher in-zone fare remain bundled into the estimate.

> Inference uses a wild cluster bootstrap because CR1 SEs are too narrow with few clusters (~37 treated zones); CR1 intervals are shown for comparison.

**Primary specification.** Volume-weighted stacked DDD, wild cluster bootstrap inference (same rationale as the DiD).

**All specifications run:**

| primary | design | weighting | trends | inference | pct | p_value | ci95_pct |
|---|---|---|---|---|---|---|---|
| * | DDD | pre-period volume | no | wild cluster bootstrap-t (rademacher, B=999, G=108) | 3.96 | 0.048 | [0.46, 7.54] |
|  | DDD | pre-period volume | no | CR1 | 3.96 | 0.0127 | [0.85, 7.17] |
|  | DDD | pre-period volume | zone x year linear | CR1 | -2.73 | 0.2548 | [-7.27, 2.04] |
|  | DDD (group totals) | implicit (totals) | no | weekly block bootstrap | 1.24 |  | [-2.99, 5.5] |
|  | placebo DDD (fake date) | pre-period volume | no | CR1 | 6.32 | 0.0415 | [0.24, 12.77] |

```sql
-- Zone membership in the Congestion Relief Zone, inferred from INTRAZONAL trips (pickup zone = dropoff zone).
-- Such a trip is charged if and only if the zone lies inside the toll area, so the share is ~1 or ~0 and reflects
-- geography, not which trips riders chose to take (the fee share of ALL pickups would be outcome-driven).
SELECT pu_zone_id,
       avg(CASE WHEN cbd_congestion_fee > 0 THEN 1.0 ELSE 0.0 END) FILTER (WHERE pu_zone_id = do_zone_id) AS intra_fee_share,
       count(*) FILTER (WHERE pu_zone_id = do_zone_id) AS intra_trips,
       avg(CASE WHEN cbd_congestion_fee > 0 THEN 1.0 ELSE 0.0 END) AS all_fee_share,
       count(*) AS trips
FROM trips WHERE pickup_date >= DATE '{start}'
GROUP BY 1
```
