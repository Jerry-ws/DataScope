# DataScope — An Analytics Workbench on 40M NYC Taxi Trips

[中文](README.md)

At tens of millions of rows, the choice of query engine and how the data is stored can make the same query tens of times slower or faster. Analysis reports often give a single number with no confidence interval and no word on whether the conclusion survives a different specification. LLMs look good at writing SQL, but they are rarely measured on questions nobody has looked at before.

**DataScope** takes one year of real NYC taxi data (40.1M trips) and puts data cleaning, query performance, statistical analysis and LLM Text-to-SQL evaluation into one tool. Performance comparisons come with their test conditions and raw timings; statistical conclusions come with confidence intervals, tests and every specification that was run, and when a different specification changes the answer, that is listed too.

Most of my time on this project went into checking that the results are right: rows that fail the ETL stay in a quarantine table, the statistical methods were first tested on synthetic data with known planted effects, and the LLM test questions were sealed as soon as they were written, with the code frozen before the run.

## Key results

| Area | Result |
|---|---|
| Query engines (40M rows, join + aggregate) | DuckDB 0.078 s, Polars 0.20 s, PostgreSQL 1.51 s, Pandas 2.88 s |
| Data layout (10M rows, one-day filter) | sorted by time it reads 2 of 82 row groups, 49.5 ms → 7.2 ms |
| Data quality | 42.1M raw rows → 40.1M, 2.03M in quarantine; in 2025-01 the checks caught fare, missing-value and quarantine rates shifting at once |
| Text-to-SQL (70 sealed questions, run once) | zero-shot 82.9%, agent 90.0%, agent + RAG tools 87.1%; neither pre-specified comparison is significant |
| Statistics | the total rain effect is not robust, the shift toward short trips is; the congestion-pricing effect is not identifiable (placebo fails) |
| Anomaly detection | 985k zone-hours, 3,507 anomalies at FDR 1%; F1 0.80 on the labeled NAB data |

## Method

```mermaid
flowchart TD
    A["TLC trip records<br/>Open-Meteo weather"] --> B["<b>ETL</b><br/>rule checks, dedup<br/>failing rows to quarantine"]
    B --> C["<b>Parquet lake</b><br/>monthly partitions<br/>sorted by time"]
    C --> D["<b>DuckDB</b><br/>read-only SQL, EXPLAIN ANALYZE"]
    D --> E["<b>Statistics</b><br/>fixed effects, FDR<br/>DiD, triple difference"]
    D --> F["<b>Text-to-SQL eval</b><br/>zero-shot, agent, RAG<br/>sealed test run once"]
    D --> G["Web app<br/>SQL, charts, data cleaning"]
```

- **ETL**: each monthly file goes into a staging table and every row is labeled with the first rule it breaks (negative amounts, distance ≤ 0, dropoff before pickup, speed over 90 mph, duplicates and so on, 10 rules). Failing rows move to a quarantine table with the reason instead of being deleted; clean plus quarantine always equals raw, and a test checks it. Files already processed are skipped by fingerprint (incremental loading), and every run writes an OpenLineage event that records which raw columns each output column comes from.
- **Data-quality monitoring**: each batch records null rates, mean fare, mean distance and the quarantine rate, and raises an alert when a metric moves more than 4 standard deviations from earlier batches. Every published partition also goes through 9 declarative checks (completeness, uniqueness, non-negative values, time order and so on, following the Deequ approach).
- **Data layout**: trips are written to Parquet sorted by pickup time and partitioned by month. A one-day query lets DuckDB skip row groups using their min/max values.
- **Statistics**: every question is run under several specifications with one designated as primary; which one, why, and which specifications disagree are all reported. The cluster-robust standard errors (CR1), the wild cluster bootstrap, Benjamini–Hochberg and Wilson intervals are written by hand in NumPy and checked on synthetic data with planted effects. If the placebo test fails, the conclusion is "not identifiable".
- **Text-to-SQL evaluation**: test-suite accuracy. A query counts as correct only if it matches on 4 database versions (full, first month, last two months, 10% sample). This lowers the risk of queries that are right by chance or have hard-coded dates or answers, but it does not prove a query means the same thing on every possible database. Results are compared by column values, not column names, and extra columns are not penalised.

### Main formulas

Test-suite accuracy ($R_{i,k}$ is the result of question $i$ on database version $k$):

```math
\mathrm{TS} = \frac{1}{N}\sum_{i=1}^{N}\ \prod_{k=1}^{4} \mathbf 1\bigl[R^{\mathrm{pred}}_{i,k} = R^{\mathrm{gold}}_{i,k}\bigr]
```

Congestion-pricing DiD for zone $z$ and day $t$, weighted by each zone's mean daily trips before the policy (WLS), standard errors clustered by zone, confidence intervals from the wild cluster bootstrap:

```math
\log(1 + Y_{zt}) = \alpha_z + \gamma_t + \beta\,(\mathrm{Treat}_z \times \mathrm{Post}_t) + \varepsilon_{zt}
```

The effect in percent is $e^{\beta} - 1$. The triple difference stacks the same window one year earlier (364 days back, weekdays aligned), replaces zone fixed effects with zone × year effects, lets $\delta$ absorb the seasonal pattern shared by both years, and reads the policy effect from $\beta_3$:

```math
\log(1 + Y_{zty}) = \alpha_{zy} + \gamma_t + \delta\,(\mathrm{Treat}_z \times \mathrm{Post}_t) + \beta_3\,(\mathrm{Treat}_z \times \mathrm{Post}_t \times \mathrm{PolicyYear}_y) + \varepsilon_{zty}
```

Anomaly detection uses Benjamini–Hochberg: sort the $m$ p-values and reject the first $k$:

```math
k = \max\Bigl\{\, i : p_{(i)} \le \tfrac{i}{m}\, q \,\Bigr\}, \qquad q = 0.01
```

### The four Text-to-SQL systems

| System | How it works |
|---|---|
| zero-shot | schema plus question, the model writes one query |
| agent | can run queries first to look at the data (`run_sql`, `describe_table`), then submits a final query |
| agent + RAG tools | the agent plus two search tools: the data dictionary and glossary (`search_docs`) and solved example questions with SQL (`search_examples`) |
| zero-shot + RAG | BM25 retrieves dictionary entries and examples and puts them straight into the prompt; the model writes one query |

The code also has self-correction, schema linking, execution feedback and multi-retry versions (`agent/text2sql.py`, 9 in total) for a step-by-step ablation; the sealed test only ran the four above.

### How the evaluation got stricter

1. **First round (46 questions)**: zero-shot 87.0%, execution feedback 91.3%, agent 84.8%, no pairwise difference significant. All three systems scored 100% on single-table and window-function questions: the questions were too easy to tell the systems apart.
2. **Development and test sets split**: those 46 questions had been looked at, failures included, so they became development questions, plus 24 harder ones (relative time, real-value lookups, distractor columns, multi-step CTEs, weather joins), 70 in total. Code and prompt changes were judged only on the development set.
3. **Sealed test set**: another 70 questions were written and self-validated by a separate LLM session (Claude) that was given neither the code of the systems under test nor the development error logs. They were sealed right away with only their SHA-256 recorded; I have not read them.
4. **Difficulty check and freeze before the run**: zero-shot scored 83.3% on the 24 hard development questions, below the 85% ceiling set in advance, so the test set stayed as it was. Hashes of all code and the knowledge base went into `results/text2sql_freeze.json`, and two comparisons were fixed in advance: agent vs zero-shot, and agent + RAG tools vs agent, each with an exact McNemar test and Holm correction.
5. **Run once**: after the results came in, no question was changed and nothing was re-run; only aggregate numbers were printed, no per-question results.

<details>
<summary>How the RAG knowledge base is built</summary>

| Source | Content |
|---|---|
| `docs/data_dictionary.md` | column meanings and code tables (payment_type, vendor, congestion fee), written in my own words from the TLC data dictionary |
| `docs/glossary.md` | definitions of revenue, tip rate, rush hours, rain thresholds, airports, relative time windows |
| value catalog (generated) | pulled from the database: 265 zone names and IDs, boroughs, months covered, payment_type counts, value ranges |
| example SQL | development questions only; the code refuses any path under `sealed/`, and a test checks it |

- Retrieval is BM25 with light stemming (rainy → rain) and column names split into parts (pu_zone_id → pu / zone / id).
- Example search leaves out the question being asked and any rewording with token overlap ≥ 0.8, so development scores are not inflated by their own answers.
- Offline retrieval evaluation without an LLM: the knowledge each question needs is labeled automatically from its gold SQL; on 33 questions and 45 facts, Recall@5 = 0.93 and MRR = 0.83. top-k was fixed at 5 and not tuned on development results afterwards.
</details>

## Data

- **NYC TLC yellow taxi trips**: 2023-10 to 2024-03 and 2024-10 to 2025-03, 12 months. Manhattan's congestion pricing started on 5 January 2025.
- **Open-Meteo hourly weather**: temperature and precipitation.
- **NAB nyc_taxi**: an NYC taxi demand series with hand-labeled anomaly windows, used to validate the anomaly detector.
- All data is downloaded from the official sources at run time and is not redistributed with this project.

After the ETL: 42.1M raw rows, 40.1M clean, 2.03M in quarantine. The most common reasons are distance ≤ 0 (about 1.03M rows) and negative amounts (about 1.02M). The 4.98M rows with a missing passenger count are kept, set to 1 and flagged.

What the data-quality checks caught on the real data: in the 2025-01 batch, the raw file's mean fare was 17.08 (earlier batches 19.53 ± 0.29), the missing passenger-count rate 15.5% (earlier batches about 9.8%) and the quarantine rate 6.5%, all out of range at once; 2025-02 and 2025-03 also had quarantine rates of 7.6% and 7.7%. That is the month congestion pricing started and the data distribution moved with it, which is a reason to be careful with the congestion-pricing analysis. 6 of the 108 post-publish checks failed, all of them "more than 10% imputed passenger counts".

## Results

![Results](docs/img/results_en.png)

### Query engines and data layout

Same machine (i7-13620H, 16 GB RAM), the same 16-thread budget for every engine (how much each one actually parallelises differs), a fresh process per cell, load and query timed separately, median of 5 runs. Peak memory is the RSS increase over a baseline taken after the libraries are imported:

| 40M rows | Load | Join + aggregate | Peak memory |
|---|---|---|---|
| **DuckDB** | 0.39 s | **0.078 s** | 1,775 MB |
| Polars | 0.47 s | 0.20 s | 1,978 MB |
| PostgreSQL 17 | 110 s (COPY) | 1.51 s | server side, not measured |
| Pandas | 0.96 s | 2.88 s | 4,106 MB |

- 3 data sizes × 4 queries: all four engines return the same results. Pandas groupby / merge is single-threaded, which is most of why it is slow.
- One-day filter on 10M rows: the unsorted file reads all 82 row groups (107 MB, 49.5 ms); sorted by time it reads 2 (1.5 MB, 7.2 ms).
- One partition per day is slower (23.7 ms) because the per-file overhead outweighs the skipped data; monthly partitions are best (6.7 ms).
- CSV 921 MB vs Parquet 147 MB; a one-column query takes 446 ms vs 12.9 ms.

<details>
<summary>Indexes and join order</summary>

| 10M rows | No index | Index |
|---|---|---|
| DuckDB, one row by trip_id (ART, mean of 500) | 3.81 ms | 0.61 ms |
| PostgreSQL, one row by trip_id (B-tree, mean of 200) | 82.8 ms | 0.47 ms |
| PostgreSQL, one day (B-tree) | 362.5 ms | 9.4 ms |

Join-then-aggregate 26.6 ms vs aggregate-then-join 23.0 ms: little difference, DuckDB's optimiser already does most of the work. Raw data: `results/engines.json`, `results/layout.json`.
</details>

### Text-to-SQL (sealed test set, 70 questions, run once)

Model gemini-3.5-flash-lite, one run per question. Because of the daily request limit, the final run and the later backfill used the quota of three Google API projects (same model, same settings):

| System | Strict accuracy | 95% CI | Latency per question | Input tokens per question |
|---|---|---|---|---|
| zero-shot | 82.9% | 72.4%–89.9% | 2.7 s | 587 |
| agent | **90.0%** | 80.8%–95.1% | 20.6 s | 9,628 |
| agent + RAG tools | 87.1% | 77.3%–93.1% | 20.8 s | 12,076 |
| zero-shot + RAG (run afterwards) | 92.9% | 84.3%–96.9% | 2.6 s | 1,426 |

| Comparison | Difference | Only A right : only B right | p | Holm-adjusted |
|---|---|---|---|---|
| agent vs zero-shot | +7.1 pts | 8 : 3 | 0.23 | 0.45 |
| agent + RAG tools vs agent | −2.9 pts | 3 : 5 | 0.73 | 0.73 |
| zero-shot + RAG vs zero-shot (run afterwards) | +10.0 pts | 8 : 1 | 0.039 | — |

- Neither pre-specified comparison is significant. For McNemar (α = 0.05, power 0.8), if about 20% of questions are right for one system and wrong for the other, 70 questions can only detect gaps of roughly 15 points or more, so this means "no evidence of a difference", not "proven equal".
- The agent is good at questions that need real values (zone names, codes): 8/8 vs 5/8 for zero-shot. On relative-time questions ("the last 7 days") it is right 8/8 on the full database but only 5/8 across all database versions. One possible reason is that it writes the date it looked up into the SQL; the SQL was not inspected question by question, to keep the test set sealed, so this is an untested hypothesis based on the gap between database versions.
- The agent with RAG tools searched the documents on 40% of questions and the examples on 4.3%; most of the time it queried the database directly.
- Cost: the agent takes about 7.6 times the latency and 16 times the input tokens of zero-shot, for a gap of 7 points that is not significant.
- zero-shot + RAG was first left out because of the API quota limit and run later with the same frozen code (hashes re-checked before the run), after the other results were known, so it is exploratory and not part of the pre-specified comparisons. Adding it to the Holm family raises its p to about 0.12. "Always show the model the documents" working better than "give it a tool and let it decide" is a hypothesis that needs a new test set to confirm.

<details>
<summary>Accuracy by category (6–8 questions each)</summary>

| Category | zero-shot | agent | agent + RAG tools | zero-shot + RAG |
|---|---|---|---|---|
| value lookup (zone names, codes) | 5/8 | 8/8 | 8/8 | 8/8 |
| multi-step CTE | 6/8 | 8/8 | 7/8 | 7/8 |
| multi-table join | 4/6 | 5/6 | 5/6 | 5/6 |
| weather join | 5/8 | 6/8 | 5/8 | 7/8 |
| window function | 5/6 | 5/6 | 6/6 | 4/6 |
| time conditions | 6/6 | 6/6 | 5/6 | 6/6 |
| relative time | 7/8 | 5/8 | 5/8 | 8/8 |
| distractor columns, multi-step stats, single table | all right | all right | all right | all right |

Raw data: `results/text2sql_final.json`, `results/text2sql_dev_check.json`.
</details>

### Analyses on the real data

| Question | Result |
|---|---|
| Does rain bring more taxi trips? | A plain rain-vs-dry comparison gives 4,662 vs 4,568 trips per hour (p = 0.28), but it is confounded by when it rains. With hour × weekday × year-month cells, holidays and temperature controlled, the primary estimate is +3.1% (95% CI −0.9% to +7.4%); only 2 of 6 specifications are significant, so the total effect is not robust. Short trips (< 2 miles) rise 5.6% and long trips 0.0%, a gap of 0.055 log points that is significant in all 6 (p < 0.001) |
| Effect of congestion pricing (DiD) | Charged zones vs control zones +2.7% (95% CI −5.4% to +11.1%), not significant; the placebo test passes |
| Effect of congestion pricing (triple difference with the year before) | The year-over-year placebo fails: **not identifiable**. The +4.0% estimate is shown for reference only |
| Any structural change in demand? | Compared with the same weekday a year earlier, the largest break (2024-11-25, +1.2%) is not significant (p = 0.58) |
| Where is revenue per hour highest? | JFK Airport, about $16,600 per active hour, ahead of LaGuardia (paired test p < 0.001) |
| Anomalous demand | 985k zone-hours; 3,507 anomalies at FDR 1%, versus 19,997 without a multiple-testing correction |
| Anomaly detector on NAB | All 5 labeled anomaly windows found, precision 0.67, F1 0.80 |

Which zones are inside the toll area: the data has no zone-to-toll-area table, so the analysis looks only at trips that start and end in the same zone. Such a trip is charged only if that zone lies inside the area, so the share is close to 1 or 0. This gives 37 charged zones and 132 control zones; after the start, 99% of trips in charged zones paid the fee and 31% in control zones (they pay only when they enter the area), which serves as a check that the split is right.

<details>
<summary>What was corrected along the way</summary>

- The first congestion-pricing DiD gave −31%. The raw totals (charged zones +3.1%, control +5.1%) showed it came from weighting every zone equally, so many small zones dominated; it now weights by volume. The unweighted version stays in the results for comparison (−29.4% on the current data).
- The second version picked charged zones by the share of all their trips that paid, but that share is itself affected by the policy and the placebo test failed. The same-zone approach above passes.
- The rain effect was +7.7% (significant) on 6 months and +3.1% (not significant) on 12. Both are reported, with 12 months as primary; the primary specification was chosen after seeing both.
- With one year of data, the winter drop was misread as a −11% structural change; with two years the test uses year-over-year growth.
- NAB precision was 0.10 before switching to negative-binomial variance (0.67 after). The change came after the first NAB result, so NAB is not a fully untouched validation set.

Raw data: `results/analyses.json`, `results/nab.json`.
</details>

## Web app

FastAPI plus plain JavaScript, no build step:

- data sources, ETL runs, quarantine, data-quality alerts, OpenLineage events
- SQL editor (a single SELECT only, with timeout and row limit) and EXPLAIN ANALYZE
- analyses: every specification, the primary one and why, placebo tests
- data cleaning: upload any CSV / Parquet; it detects the encoding (including Big5), date formats (including Taiwan's ROC years) and European numbers, suggests cleaning rules, and checks for target leakage, class imbalance and train/test drift; the source file is never changed
- AI analyst: Claude or Gemini queries the database through tools; every number in the answer has to match a query result, and numbers that don't are flagged (a matching number does not guarantee a correct interpretation)

SQL from users and from the agent is checked with DuckDB's own parser first and only a single SELECT / EXPLAIN is allowed; the database connection has external access turned off and can only read files inside the data folder.

![Web app](docs/img/app.png)

To try the interface without an API key or a download, using synthetic data:

```powershell
pip install -r requirements.txt
$env:DATASCOPE_DATA_DIR = "$HOME\datascope-demo"
python -m datascope generate --months 3 --rows 300000
python -m datascope etl
python -m datascope serve
```

Open http://127.0.0.1:8765. The synthetic data has known effects planted in it (for example +12% when it rains); it only checks that the methods recover the right answer and says nothing about New York.

## Tests

45 tests, all offline with no real LLM calls: the ETL (clean plus quarantine equals raw, incremental loading), read-only SQL and file-access limits, every analysis recovering the effects planted in synthetic data (DiD and triple difference included), test-suite accuracy catching SQL with hard-coded answers, the wild cluster bootstrap, the agent's tool loop (with a fake LLM client), 429 retries and the daily-quota stop, resuming an evaluation from its checkpoint, RAG never reading sealed files, and messy data for the cleaning tool (Big5, mixed date formats, ROC years, European numbers, a memory test with 1M rows).

## What I learned

- How the data is stored mattered more than which engine runs the query: the same DuckDB went from 49.5 ms to 7.2 ms on a one-day query just by sorting by time, but splitting too finely (one partition per day) made it slower again.
- A statistical result is not right just because it came out of a regression. The −31% congestion-pricing effect looked like a finding until the raw totals showed it was a weighting problem, and the treatment group was at first defined with a variable the policy itself affects. Now I look at the raw numbers first, then the placebo test, and only then the coefficient.
- "The agent is better" has to be shown. The first question set was too easy to separate the systems; on the sealed set the agent was 7 points ahead but not significantly, at a much higher cost, while the simple approach of putting the documents into the prompt did best (as an exploratory result).
- Sealing the test set, freezing the code and fixing the comparisons in advance limits what I can still adjust, but it makes the final numbers easier to trust.

## Limitations

- One city, one year. What is observed is completed trips, the smaller of demand and driver supply, not demand itself.
- Neither method settles the effect of congestion pricing; the two winters also differ in other ways (tourism recovery, competition with Uber and similar apps). Charged zones are inferred from fee records and were not checked against the official toll-area map.
- Text-to-SQL covers one model, 70 questions and one run each; the questions were written by Claude and may not match how real users ask.
- The test answers were checked automatically and by the author, without an independent human review.
- The sealed test set is not published (it is kept for testing later versions), so outsiders cannot check the 70 test results question by question. The 70 development questions and their gold SQL are public (`datascope/bench/questions.yaml`) and can be used to check the whole evaluation pipeline.
- The OS file cache was not cleared for these benchmarks (that needs administrator rights), so "cold" means a fresh process whose files may already be cached. Performance results are descriptive (medians), without significance tests.

## Reproduce

Python 3.13; package versions are in `requirements.txt`.

```powershell
pip install -r requirements.txt
python -m pytest -q tests                                  # unit tests (all offline)
python -m datascope download-nyc --months 2023-10,2023-11,2023-12,2024-01,2024-02,2024-03,2024-10,2024-11,2024-12,2025-01,2025-02,2025-03
python -m datascope etl                                    # ~750 MB download, a few GB of disk
python -m datascope analyze                                # statistical analyses
python -m datascope nab                                    # anomaly detector validation
docker compose up -d                                       # PostgreSQL (engine comparison, optional)
python -m datascope bench-a --sizes 1000000,10000000,40000000
python -m datascope bench-b --rows 10000000
python -m datascope report                                 # collects everything into REPORT.md
python scripts/plot_readme.py en                           # README chart
```

Text-to-SQL needs a Gemini or Claude API key (in `.env`, see `.env.example`):

```powershell
python -m datascope rag-build                              # build the knowledge base
python -m datascope rag-eval                               # offline retrieval evaluation (no API)
python -m datascope validate-gold                          # check every gold query runs on all 4 database versions
python -m datascope bench-c --systems zero_shot,agent --models gemini-3.5-flash-lite
python -m datascope run-plan --plan dev                    # waits when the daily request limit is hit, then resumes from checkpoints
```

The sealed test set is not published; `final-report` prints aggregate numbers only. Data goes to `~/datascope-data` by default; set `DATASCOPE_DATA_DIR` to use another drive.

Main code: `datascope/etl/pipeline.py` (ETL and data quality), `engine/analyses.py`, `engine/stats.py` (statistics), `bench/perf.py`, `bench/optimize.py` (performance), `bench/text2sql_eval.py` (test-suite evaluation), `agent/` (agent, RAG, LLM providers), `cleaning.py` (general data cleaning), `web/` (web app).

## Data sources and references

- NYC Taxi & Limousine Commission. *TLC Trip Record Data* (NYC Open Data terms of use)
- Open-Meteo Historical Weather API (CC BY 4.0, Weather data by Open-Meteo.com)
- Lavin, A., & Ahmad, S. (2015). Evaluating real-time anomaly detection algorithms – the Numenta Anomaly Benchmark. *IEEE ICMLA*. (NAB data is AGPL-3.0 and downloaded at run time)
- Zhong, R., Yu, T., & Klein, D. (2020). Semantic evaluation for text-to-SQL with distilled test suites. *EMNLP*.
- Schelter, S., et al. (2018). Automating large-scale data quality verification. *PVLDB*, 11(12), 1781–1794.
- Raasveldt, M., et al. (2018). Fair benchmarking considered difficult: Common pitfalls in database performance testing. *DBTest*.
- Cameron, A. C., Gelbach, J. B., & Miller, D. L. (2008). Bootstrap-based improvements for inference with clustered errors. *Review of Economics and Statistics*, 90(3), 414–427.
- Benjamini, Y., & Hochberg, Y. (1995). Controlling the false discovery rate. *Journal of the Royal Statistical Society B*, 57(1), 289–300.
- Brodeur, A., & Nield, K. (2018). An empirical analysis of taxi, Lyft and Uber rides: Evidence from weather shocks in NYC. *Journal of Economic Behavior & Organization*, 152, 1–16.
