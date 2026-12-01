# DataScope — 紐約計程車 4,000 萬筆資料的分析平台

[English](README.en.md)

資料一多，Pandas 就跑不動；分析報告常常只給一個數字，沒有信賴區間，也沒說換個設定結論還在不在；LLM 寫 SQL 看起來很準，但很少在沒看過的題目上量過。

**DataScope** 用紐約市一年份的真實計程車資料（4,011 萬筆），把資料清洗、查詢效能、統計分析和 LLM Text-to-SQL 評估做成同一套工具。每個結論都附 SQL、統計檢定和結果檔，換規格時結論變了也會列出來。

## 方法

```mermaid
flowchart TD
    A["TLC 行程資料<br/>Open-Meteo 天氣"] --> B["<b>ETL</b><br/>規則檢查、去重<br/>不合格的列進隔離區"]
    B --> C["<b>Parquet 資料湖</b><br/>依月分區、依時間排序"]
    C --> D["<b>DuckDB</b><br/>唯讀 SQL、EXPLAIN ANALYZE"]
    D --> E["<b>統計分析</b><br/>固定效果迴歸、FDR<br/>DiD、三重差分"]
    D --> F["<b>Text-to-SQL 評估</b><br/>zero-shot、agent、RAG<br/>封存測試集只跑一次"]
    D --> G["網頁介面<br/>SQL、圖表、資料清洗"]
```

- **ETL**：不合格的列（負金額、距離為 0、重複、日期超出範圍）移到隔離區並記下原因，不直接刪；清洗後加隔離區一定等於原始資料，有測試檢查。每批資料記錄缺值率、平均票價等指標，和前幾批相比偏離超過 4 個標準差就告警。
- **資料佈局**：依上車時間排序寫入 Parquet，再依月分區。查一天的資料時，DuckDB 靠每個 row group 的最大最小值跳過不相關的區塊。
- **統計分析**：每個問題都跑多個規格，並指定一個主規格；主規格是哪個、為什麼選它、哪些規格結論不同，全部列出。處理組少的 DiD 用 wild cluster bootstrap 算信賴區間。安慰劑檢定沒過，結論就寫「無法識別」。
- **Text-to-SQL 評估**：用 test-suite accuracy，同一個 SQL 要在 4 個資料庫版本（全部、第一個月、最後兩個月、10% 抽樣）上都答對才算對，寫死日期或答案的 SQL 會被抓出來。

### Text-to-SQL 的四個系統

| 系統 | 做法 |
|---|---|
| zero-shot | 給 schema 和問題，模型直接寫一個 SQL |
| agent | 可以先執行查詢看資料（`run_sql`、`describe_table`），再提交最終 SQL |
| agent + RAG 工具 | agent 再加兩個搜尋工具：查資料字典與名詞定義（`search_docs`）、查類似題的範例 SQL（`search_examples`） |
| zero-shot + RAG | 先用 BM25 檢索資料字典和範例，直接放進提示，模型寫一個 SQL |

測試題之前先在開發題上確認流程：

- 開發題 70 題，用來改程式和提示詞。
- 測試題 70 題，由另一個沒看過系統程式和開發題失敗案例的 Claude 工作階段撰寫並自行驗證，寫完就封存，只記錄 SHA-256。
- 跑測試之前先凍結所有程式和知識庫的雜湊值（`results/text2sql_freeze.json`），事先指定兩個比較：agent vs zero-shot、agent + RAG 工具 vs agent，用 McNemar 檢定並以 Holm 校正。

## 資料

- **NYC TLC 黃色計程車**：2023-10～2024-03、2024-10～2025-03 共 12 個月，原始 4,214 萬筆，清洗後 4,011 萬筆，203 萬筆進隔離區。2025-01-05 起曼哈頓開徵壅塞費。
- **Open-Meteo 每小時天氣**：氣溫、降雨量。
- **NAB nyc_taxi**：有人工標註異常時段的紐約計程車需求序列，用來驗證異常偵測。
- 資料都在執行時從官方網址下載，不隨本專案散布。

## 成果

![測試結果](docs/img/results.png)

### 查詢引擎與資料佈局

同一台電腦（i7-13620H、16 GB RAM）、所有引擎都用 16 執行緒，每格在新的行程裡跑，載入和查詢分開計時，取 5 次中位數：

| 4,000 萬筆 | 載入 | join + 聚合 | 記憶體峰值 |
|---|---|---|---|
| **DuckDB** | 0.39 s | **0.078 s** | 1,775 MB |
| Polars | 0.47 s | 0.20 s | 1,978 MB |
| PostgreSQL 17 | 110 s（COPY） | 1.51 s | 伺服器端，沒量 |
| Pandas | 0.96 s | 2.88 s | 4,106 MB |

- 3 種資料量 × 4 個查詢，四個引擎的結果全部一致。Pandas 的 groupby / merge 本身是單執行緒，這是它慢的主要原因。
- 1,000 萬筆查一天的資料：未排序要讀全部 82 個 row group（107 MB、49.5 ms）；依時間排序後只讀 2 個（1.5 MB、7.2 ms）。
- 每天一個分區反而變慢（23.7 ms），每個檔案的固定開銷大於跳過資料的好處；依月分區最好（6.7 ms）。
- CSV 921 MB，Parquet 147 MB；只讀一欄的查詢 446 ms 對 12.9 ms。

### Text-to-SQL（封存測試集，70 題，只跑一次）

模型 gemini-3.5-flash-lite，每題 1 次：

| 系統 | 嚴格正確率 | 95% 信賴區間 | 每題延遲 | 每題輸入 tokens |
|---|---|---|---|---|
| zero-shot | 82.9% | 72.4%～89.9% | 2.7 s | 587 |
| agent | **90.0%** | 80.8%～95.1% | 20.6 s | 9,628 |
| agent + RAG 工具 | 87.1% | 77.3%～93.1% | 20.8 s | 12,076 |
| zero-shot + RAG（事後補跑） | 92.9% | 84.3%～96.9% | 2.6 s | 1,426 |

| 比較 | 差距 | 只有 A 對 : 只有 B 對 | p | Holm 校正後 |
|---|---|---|---|---|
| agent vs zero-shot | +7.1 點 | 8 : 3 | 0.23 | 0.45 |
| agent + RAG 工具 vs agent | −2.9 點 | 3 : 5 | 0.73 | 0.73 |
| zero-shot + RAG vs zero-shot（事後補跑） | +10.0 點 | 8 : 1 | 0.039 | — |

- 兩個事先指定的比較都不顯著。70 題大約只能偵測 15 個百分點以上的差距，所以這是「沒有證據顯示有差」，不是「證明一樣」。
- agent 擅長要查實際值的題目（區域名稱、代碼）：8/8，zero-shot 5/8。但相對時間的題目（「最近 7 天」這類）在完整資料庫上 8/8 都對，換成其他資料庫版本只剩 5/8，最可能是把查到的日期寫死在 SQL 裡。為了不讓測試題外洩，沒有逐題看 SQL，這是從分數推回來的。
- agent + RAG 工具只有 40% 的題目查了文件、4.3% 查了範例，多數時候直接查資料庫。
- zero-shot + RAG 原本因為 API 額度被刪掉，看過其他結果後才用同一份凍結程式補跑（雜湊值補跑前重新比對過），所以只當參考，不算在事先指定的比較裡；和兩個主要比較一起做 Holm 校正，p 會變成約 0.12。「一定讓模型看到文件」比「給工具讓它自己決定查不查」好，這只是假設，要用新的一批測試題才能確認。

<details>
<summary>各類別正確率（每類 6～8 題）</summary>

| 類別 | zero-shot | agent | agent + RAG 工具 | zero-shot + RAG |
|---|---|---|---|---|
| 查值（區域名、代碼） | 5/8 | 8/8 | 8/8 | 8/8 |
| 多步驟 CTE | 6/8 | 8/8 | 7/8 | 7/8 |
| 多表 join | 4/6 | 5/6 | 5/6 | 5/6 |
| 天氣 join | 5/8 | 6/8 | 5/8 | 7/8 |
| window function | 5/6 | 5/6 | 6/6 | 4/6 |
| 時間條件 | 6/6 | 6/6 | 5/6 | 6/6 |
| 相對時間 | 7/8 | 5/8 | 5/8 | 8/8 |
| 干擾欄位、多步驟統計、單表 | 全對 | 全對 | 全對 | 全對 |

開發題上 zero-shot 在 24 題困難題的正確率是 83.3%，低於事先訂的 85% 門檻，所以測試題沒有改。原始資料：`results/text2sql_final.json`、`results/text2sql_dev_check.json`。
</details>

### 真實資料的分析結果

| 問題 | 結果 |
|---|---|
| 下雨會不會讓計程車變多 | 主規格 +3.1%（95% CI −0.9%～+7.4%），6 個規格只有 2 個顯著，總效果不穩定。但下雨時行程往短程移動很穩定：短程比長程多 0.055 log points，6 個規格都顯著（p < 0.001） |
| 壅塞費的影響（DiD） | 收費區相對對照區 +2.7%（95% CI −5.4%～+11.1%），不顯著 |
| 壅塞費的影響（加前一年同期的三重差分） | 跨年安慰劑檢定失敗，**無法識別**。估計值 +4.0% 只列出來參考 |
| 需求有沒有結構性改變 | 和前一年同一星期幾比較，最大的斷點（2024-11-25，+1.2%）不顯著（p = 0.58） |
| 異常需求 | 98.5 萬個「區域 × 小時」，FDR 1% 下 3,507 個異常；不做多重比較校正會有 19,997 個 |
| 異常偵測驗證（NAB） | 5 個標註的異常時段全部抓到，precision 0.67、F1 0.80 |

<details>
<summary>過程中修正過的地方</summary>

- 壅塞費 DiD 第一版得到 −31%。回頭看原始總量（收費區 +3.1%、對照區 +5.1%），發現是每個區域權重相同造成的，改成依流量加權。
- 第二版用「收費行程的比例」決定哪些區域算收費區，但這個比例本身會被政策影響，安慰劑檢定失敗；改成只看同一區上下車的行程（只由地理位置決定）後通過。
- 雨天效果用 6 個月資料是 +7.7%（顯著），12 個月變成 +3.1%（不顯著）。兩個都列出，以 12 個月為主；主規格是看過兩個結果後才指定的。
- 只有一年資料時，冬天的需求下降被誤判成 −11% 的結構性改變；有兩年資料後改成年增率。
- NAB 的 precision 原本只有 0.10，改用負二項分佈的變異數後到 0.67。這個修改是在看過第一次 NAB 結果後才加的，所以 NAB 不算完全沒碰過的驗證集。

原始資料：`results/analyses.json`、`results/nab.json`。
</details>

## 網頁介面

FastAPI + 原生 JavaScript，沒有建置步驟：

- 資料來源、ETL 執行紀錄、資料品質告警
- SQL 編輯器（只允許單一 SELECT，有逾時和列數上限）、EXPLAIN ANALYZE
- 分析結果：每個分析的所有規格、主規格與理由、安慰劑檢定
- 資料清洗：上傳任何 CSV / Parquet，自動偵測編碼（含 Big5）、日期格式（含民國年）、歐式數字，建議清洗規則，原檔不動
- AI 分析師：Claude 或 Gemini 透過工具查詢資料庫，回答中的每個數字都要對得上某次查詢的結果，對不上的會標出來

![網頁介面](docs/img/app.png)

不用 API key、不用下載，用合成資料先看介面：

```powershell
pip install -r requirements.txt
$env:DATASCOPE_DATA_DIR = "$HOME\datascope-demo"
python -m datascope generate --months 3 --rows 300000
python -m datascope etl
python -m datascope serve
```

打開 http://127.0.0.1:8765 。合成資料裡埋了已知的效果（例如下雨 +12%），只用來檢查方法能不能找回正確答案，不能拿來當紐約的結論。

## 限制

- 只有一座城市、一年份的資料；觀察到的是「完成的行程」，等於需求和司機供給取小的那個，不是真正的需求。
- 壅塞費兩個方法都無法確定效果，兩個冬天之間還有其他差異（觀光恢復、和 Uber 等平台的競爭）。
- Text-to-SQL 只測了一個模型、70 題、每題 1 次；題目由 Claude 撰寫，可能和真實使用者的問法不同。
- 測試題的標準答案經過自動驗證和作者檢查，沒有獨立的人工審查。
- 效能測試在 Windows 上沒辦法清掉作業系統的檔案快取，所以「冷啟動」是新行程、但檔案已在快取裡。

## 重現

```powershell
pip install -r requirements.txt
python -m pytest -q tests                                  # 單元測試（全部離線）
python -m datascope download-nyc --months 2023-10,2023-11,2023-12,2024-01,2024-02,2024-03,2024-10,2024-11,2024-12,2025-01,2025-02,2025-03
python -m datascope etl                                    # 約 750 MB 下載、數 GB 磁碟
python -m datascope analyze                                # 統計分析
python -m datascope nab                                    # 異常偵測驗證
docker compose up -d                                       # PostgreSQL（效能比較用，可省略）
python -m datascope bench-a --sizes 1000000,10000000,40000000
python -m datascope bench-b --rows 10000000
python -m datascope report                                 # 彙整成 REPORT.md
python scripts/plot_readme.py                              # README 的圖
```

Text-to-SQL 需要 Gemini 或 Claude 的 API key（寫在 `.env`，範例見 `.env.example`）：

```powershell
python -m datascope rag-build                              # 建知識庫
python -m datascope validate-gold                          # 檢查標準答案在 4 個資料庫版本上都能跑
python -m datascope bench-c --systems zero_shot,agent --models gemini-3.5-flash-lite
python -m datascope run-plan --plan dev                    # 免費額度用完會自動等待、換 key、從斷點繼續
```

封存測試集不公開，之後還要用來測新版本；`final-report` 只輸出彙總數字。資料預設放在 `~/datascope-data`，用 `DATASCOPE_DATA_DIR` 可以改到其他磁碟。

主要程式：`datascope/etl/pipeline.py`（ETL 與資料品質）、`engine/analyses.py`、`engine/stats.py`（統計方法）、`bench/perf.py`、`bench/optimize.py`（效能實驗）、`bench/text2sql_eval.py`（test-suite 評估）、`agent/`（agent、RAG、LLM 介面）、`cleaning.py`（通用資料清洗）、`web/`（網頁）。

## 資料來源與參考文獻

- NYC Taxi & Limousine Commission. *TLC Trip Record Data*（NYC Open Data 使用條款）
- Open-Meteo Historical Weather API（CC BY 4.0，Weather data by Open-Meteo.com）
- Lavin, A., & Ahmad, S. (2015). Evaluating real-time anomaly detection algorithms – the Numenta Anomaly Benchmark. *IEEE ICMLA*.（NAB 資料為 AGPL-3.0，執行時下載）
- Zhong, R., Yu, T., & Klein, D. (2020). Semantic evaluation for text-to-SQL with distilled test suites. *EMNLP*.
- Raasveldt, M., et al. (2018). Fair benchmarking considered difficult: Common pitfalls in database performance testing. *DBTest*.
- Cameron, A. C., Gelbach, J. B., & Miller, D. L. (2008). Bootstrap-based improvements for inference with clustered errors. *Review of Economics and Statistics*, 90(3), 414–427.
- Benjamini, Y., & Hochberg, Y. (1995). Controlling the false discovery rate. *Journal of the Royal Statistical Society B*, 57(1), 289–300.
- Brodeur, A., & Nield, K. (2018). An empirical analysis of taxi, Lyft and Uber rides: Evidence from weather shocks in NYC. *Journal of Economic Behavior & Organization*, 152, 1–16.
