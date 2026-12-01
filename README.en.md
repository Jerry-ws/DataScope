# DataScope — An Analytics Workbench on 40M NYC Taxi Trips

[中文](README.md)

At tens of millions of rows, the choice of query engine and how the data is stored can make the same query tens of times slower or faster. Analysis reports often give a single number with no confidence interval and no word on whether the conclusion survives a different specification. LLMs look good at writing SQL, but they are rarely measured on questions nobody has looked at before.

**DataScope** takes one year of real NYC taxi data (40.1M trips) and puts data cleaning, query performance, statistical analysis and LLM Text-to-SQL evaluation into one tool. Performance comparisons come with their test conditions and raw timings; statistical conclusions come with confidence intervals, tests and every specification that was run, and when a different specification changes the answer, that is listed too.

## Key results

| Area | Result |
|---|---|
| Query engines (40M rows, join + aggregate) | DuckDB 0.078 s, Polars 0.20 s, PostgreSQL 1.51 s, Pandas 2.88 s |
| Data layout (10M rows, one-day filter) | sorted by time it reads 2 of 82 row groups, 49.5 ms → 7.2 ms |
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

- **ETL**: rows that fail a rule (negative amounts, zero distance, duplicates, dates out of range) move to a quarantine table with the reason, instead of being deleted; clean plus quarantine always equals raw, and a test checks it. Each batch records metrics such as null rates and mean fare, and raises an alert when a metric moves more than 4 standard deviations from earlier batches.
- **Data layout**: trips are written to Parquet sorted by pickup time and partitioned by month. A one-day query lets DuckDB skip row groups using their min/max values.
- **Statistics**: every question is run under several specifications with one designated as primary; which one, why, and which specifications disagree are all reported. DiD with few treated zones uses the wild cluster bootstrap for confidence intervals. If the placebo test fails, the conclusion is "not identifiable".
- **Text-to-SQL evaluation**: test-suite accuracy. A query counts as correct only if it matches on 4 database versions (full, first month, last two months, 10% sample). This lowers the risk of queries that are right by chance or have hard-coded dates or answers, but it does not prove a query means the same thing on every possible database.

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

Before the test set, the pipeline was checked on a development set:

- 70 development questions, used to change code and prompts.
- 70 test questions, written and self-validated by a separate LLM session (Claude) that was given neither the code of the systems under test nor the development error logs, then sealed with only their SHA-256 recorded.
- Before the test run, hashes of all code and the knowledge base were frozen (`results/text2sql_freeze.json`) and two comparisons were fixed in advance: agent vs zero-shot, and agent + RAG tools vs agent, each with an exact McNemar test and Holm correction.

## Data

- **NYC TLC yellow taxi trips**: 2023-10 to 2024-03 and 2024-10 to 2025-03, 12 months. 42.1M raw rows, 40.1M after cleaning, 2.03M in quarantine. Manhattan's congestion pricing started on 5 January 2025.
- **Open-Meteo hourly weather**: temperature and precipitation.
- **NAB nyc_taxi**: an NYC taxi demand series with hand-labeled anomaly windows, used to validate the anomaly detector.
- All data is downloaded from the official sources at run time and is not redistributed with this project.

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

### Text-to-SQL (sealed test set, 70 questions, run once)

Model gemini-3.5-flash-lite, one run per question. Because of the daily request limit, the final run used the quota of two Google API projects (same model, same settings):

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

On the 24 hard development questions zero-shot scored 83.3%, below the 85% ceiling set in advance, so the test set was left unchanged. Raw data: `results/text2sql_final.json`, `results/text2sql_dev_check.json`.
</details>

### Analyses on the real data

| Question | Result |
|---|---|
| Does rain bring more taxi trips? | Primary estimate +3.1% (95% CI −0.9% to +7.4%); only 2 of 6 specifications are significant, so the total effect is not robust. The shift toward short trips is: short minus long +0.055 log points, significant in all 6 (p < 0.001) |
| Effect of congestion pricing (DiD) | Charged zones vs control zones +2.7% (95% CI −5.4% to +11.1%), not significant |
| Effect of congestion pricing (triple difference with the year before) | The year-over-year placebo fails: **not identifiable**. The +4.0% estimate is shown for reference only |
| Any structural change in demand? | Compared with the same weekday a year earlier, the largest break (2024-11-25, +1.2%) is not significant (p = 0.58) |
| Anomalous demand | 985k zone-hours; 3,507 anomalies at FDR 1%, versus 19,997 without a multiple-testing correction |
| Anomaly detector on NAB | All 5 labeled anomaly windows found, precision 0.67, F1 0.80 |

<details>
<summary>What was corrected along the way</summary>

- The first congestion-pricing DiD gave −31%. The raw totals (charged zones +3.1%, control +5.1%) showed it came from weighting every zone equally; it now weights by volume.
- The second version picked charged zones by their share of charged trips, but that share is itself affected by the policy and the placebo test failed. Using only trips that start and end in the same zone (decided by geography alone) passes.
- The rain effect was +7.7% (significant) on 6 months and +3.1% (not significant) on 12. Both are reported, with 12 months as primary; the primary specification was chosen after seeing both.
- With one year of data, the winter drop was misread as a −11% structural change; with two years the test uses year-over-year growth.
- NAB precision was 0.10 before switching to negative-binomial variance (0.67 after). The change came after the first NAB result, so NAB is not a fully untouched validation set.

Raw data: `results/analyses.json`, `results/nab.json`.
</details>

## Web app

FastAPI plus plain JavaScript, no build step:

- data sources, ETL runs, data-quality alerts
- SQL editor (a single SELECT only, with timeout and row limit) and EXPLAIN ANALYZE
- analyses: every specification, the primary one and why, placebo tests
- data cleaning: upload any CSV / Parquet; it detects the encoding (including Big5), date formats (including Taiwan's ROC years) and European numbers, suggests cleaning rules and never changes the source file
- AI analyst: Claude or Gemini queries the database through tools; every number in the answer has to match a query result, and numbers that don't are flagged (a matching number does not guarantee a correct interpretation)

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

## Limitations

- One city, one year. What is observed is completed trips, the smaller of demand and driver supply, not demand itself.
- Neither method settles the effect of congestion pricing; the two winters also differ in other ways (tourism recovery, competition with Uber and similar apps).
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
python -m datascope validate-gold                          # check every gold query runs on all 4 database versions
python -m datascope bench-c --systems zero_shot,agent --models gemini-3.5-flash-lite
python -m datascope run-plan --plan dev                    # waits when the daily request limit is hit, then resumes from checkpoints
```

The sealed test set is not published, so it can still be used for later versions; `final-report` prints aggregate numbers only. Data goes to `~/datascope-data` by default; set `DATASCOPE_DATA_DIR` to use another drive.

Main code: `datascope/etl/pipeline.py` (ETL and data quality), `engine/analyses.py`, `engine/stats.py` (statistics), `bench/perf.py`, `bench/optimize.py` (performance), `bench/text2sql_eval.py` (test-suite evaluation), `agent/` (agent, RAG, LLM providers), `cleaning.py` (general data cleaning), `web/` (web app).

## Data sources and references

- NYC Taxi & Limousine Commission. *TLC Trip Record Data* (NYC Open Data terms of use)
- Open-Meteo Historical Weather API (CC BY 4.0, Weather data by Open-Meteo.com)
- Lavin, A., & Ahmad, S. (2015). Evaluating real-time anomaly detection algorithms – the Numenta Anomaly Benchmark. *IEEE ICMLA*. (NAB data is AGPL-3.0 and downloaded at run time)
- Zhong, R., Yu, T., & Klein, D. (2020). Semantic evaluation for text-to-SQL with distilled test suites. *EMNLP*.
- Raasveldt, M., et al. (2018). Fair benchmarking considered difficult: Common pitfalls in database performance testing. *DBTest*.
- Cameron, A. C., Gelbach, J. B., & Miller, D. L. (2008). Bootstrap-based improvements for inference with clustered errors. *Review of Economics and Statistics*, 90(3), 414–427.
- Benjamini, Y., & Hochberg, Y. (1995). Controlling the false discovery rate. *Journal of the Royal Statistical Society B*, 57(1), 289–300.
- Brodeur, A., & Nield, K. (2018). An empirical analysis of taxi, Lyft and Uber rides: Evidence from weather shocks in NYC. *Journal of Economic Behavior & Organization*, 152, 1–16.
