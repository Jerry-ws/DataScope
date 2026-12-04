# DataScope — 紐約計程車 4,000 萬筆資料的分析平台

[English](README.en.md)

資料到幾千萬筆，查詢工具的選擇和資料怎麼存，會讓同一個查詢差上幾十倍；分析報告常常只給一個數字，沒有信賴區間，也沒說換個設定結論還在不在；LLM 寫 SQL 看起來很準，但很少在沒看過的題目上量過。

**DataScope** 用紐約市一年份的真實計程車資料（4,011 萬筆），把資料清洗、查詢效能、統計分析和 LLM Text-to-SQL 評估做成同一套工具。效能比較附測試條件與原始時間；統計結論附信賴區間、檢定和所有跑過的規格，換規格時結論變了也會列出來。

這個專案我花最多時間的，是確認結果是對的：ETL 不合格的資料留在隔離區、統計方法先在埋好答案的合成資料上測過、LLM 的測試題寫完就封存，跑之前先把程式凍結。

## 核心成果

| 項目 | 結果 |
|---|---|
| 查詢引擎（4,000 萬筆、join + 聚合） | DuckDB 0.078 s、Polars 0.20 s、PostgreSQL 1.51 s、Pandas 2.88 s |
| 資料佈局（1,000 萬筆、查一天） | 依時間排序後只讀 2/82 個 row group，49.5 ms → 7.2 ms |
| 資料品質 | 4,214 萬筆原始資料 → 4,011 萬筆，203 萬筆進隔離區；2025-01 自動抓到票價、缺值率、隔離率同時偏移 |
| Text-to-SQL（封存 70 題、只跑一次） | zero-shot 82.9%、agent 90.0%、agent + RAG 工具 87.1%；事先指定的兩個比較都不顯著 |
| 統計分析 | 雨天總效果不穩定，但往短程移動很穩定；壅塞費的效果無法識別（安慰劑檢定失敗） |
| 異常偵測 | 98.5 萬個「區域 × 小時」，FDR 1% 下 3,507 個異常；NAB 標註資料 F1 0.80 |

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

- **ETL**：每個月份的檔案先進暫存表，每一列標上它違反的第一條規則（負金額、距離 ≤ 0、時間顛倒、時速超過 90 英里、重複等 10 條）。不合格的列移到隔離區並記下原因，不直接刪；清洗後加隔離區一定等於原始資料，有測試檢查。已處理過的檔案用指紋跳過（增量載入），每次處理都寫一筆 OpenLineage 事件，記錄每個輸出欄位來自哪些原始欄位。
- **資料品質監控**：每批資料記錄缺值率、平均票價、平均距離、隔離率，和前面幾批相比偏離超過 4 個標準差就告警；發布後的分區再跑一組宣告式檢查（完整性、唯一性、非負、時間順序等 9 條，參考 Deequ 的做法）。
- **資料佈局**：依上車時間排序寫入 Parquet，再依月分區。查一天的資料時，DuckDB 靠每個 row group 的最大最小值跳過不相關的區塊。
- **統計分析**：每個問題都跑多個規格，並指定一個主規格；主規格是哪個、為什麼選它、哪些規格結論不同，全部列出。叢集穩健標準誤（CR1）、wild cluster bootstrap、Benjamini–Hochberg、Wilson 區間都是自己用 NumPy 寫的，再用合成資料確認能找回埋好的效果。安慰劑檢定沒過，結論就寫「無法識別」。
- **Text-to-SQL 評估**：用 test-suite accuracy，同一個 SQL 要在 4 個資料庫版本（全部、第一個月、最後兩個月、10% 抽樣）上都答對才算對，可以降低「碰巧答對」和寫死日期或答案的風險，但不保證 SQL 在任何資料庫上語意都正確。比對時看欄位的值、不看欄位名稱，多回傳的欄位不扣分。

### 主要公式

Test-suite accuracy（$R_{i,k}$ 是第 $i$ 題在第 $k$ 個資料庫版本上的查詢結果）：

```math
\mathrm{TS} = \frac{1}{N}\sum_{i=1}^{N}\ \prod_{k=1}^{4} \mathbf 1\bigl[R^{\mathrm{pred}}_{i,k} = R^{\mathrm{gold}}_{i,k}\bigr]
```

壅塞費 DiD：區域 $z$、日期 $t$，用每個區域開徵前的平均日行程數加權（WLS），標準誤以區域為群集、信賴區間用 wild cluster bootstrap：

```math
\log(1 + Y_{zt}) = \alpha_z + \gamma_t + \beta\,(\mathrm{Treat}_z \times \mathrm{Post}_t) + \varepsilon_{zt}
```

效果換算成百分比是 $e^{\beta} - 1$。三重差分把前一年同期（相差 364 天、星期對齊）疊進來，區域固定效果改成「區域 × 年」，$\delta$ 吸收兩年共有的季節性，$\beta_3$ 是政策效果：

```math
\log(1 + Y_{zty}) = \alpha_{zy} + \gamma_t + \delta\,(\mathrm{Treat}_z \times \mathrm{Post}_t) + \beta_3\,(\mathrm{Treat}_z \times \mathrm{Post}_t \times \mathrm{PolicyYear}_y) + \varepsilon_{zty}
```

異常偵測的多重比較用 Benjamini–Hochberg：$m$ 個 p 值由小到大排序，拒絕前 $k$ 個：

```math
k = \max\Bigl\{\, i : p_{(i)} \le \tfrac{i}{m}\, q \,\Bigr\}, \qquad q = 0.01
```

### Text-to-SQL 的四個系統

| 系統 | 做法 |
|---|---|
| zero-shot | 給 schema 和問題，模型直接寫一個 SQL |
| agent | 可以先執行查詢看資料（`run_sql`、`describe_table`），再提交最終 SQL |
| agent + RAG 工具 | agent 再加兩個搜尋工具：查資料字典與名詞定義（`search_docs`）、查類似題的範例 SQL（`search_examples`） |
| zero-shot + RAG | 先用 BM25 檢索資料字典和範例，直接放進提示，模型寫一個 SQL |

程式裡另外還做了自我修正、schema linking、執行回饋、多次重試等版本（`agent/text2sql.py`，共 9 種），用來做逐步消融；最後的封存測試只跑上面四種。

### 評估是怎麼一步步變嚴格的

1. **第一輪（46 題）**：zero-shot 87.0%、執行回饋 91.3%、agent 84.8%，兩兩比較都不顯著。單表和 window function 兩類三個系統都是 100%，題目太簡單，分不出系統。
2. **開發題與測試題分開**：這 46 題已經看過失敗原因，之後只當開發題，再加 24 題較難的（相對時間、要查實際值、干擾欄位、多步驟 CTE、天氣 join），共 70 題。改程式、改提示詞都只看開發題。
3. **測試題封存**：另外 70 題由一個獨立的 LLM 工作階段（Claude）撰寫並自行驗證；撰寫時沒有提供待測系統的程式，也沒有開發題的錯誤紀錄。寫完就封存，只記錄 SHA-256，我沒有看過題目內容。
4. **跑之前先檢查難度、凍結程式**：zero-shot 在 24 題困難開發題是 83.3%，低於事先訂的 85% 門檻，測試題不用改。所有程式和知識庫的雜湊值記在 `results/text2sql_freeze.json`，並事先指定兩個比較：agent vs zero-shot、agent + RAG 工具 vs agent，用 McNemar 檢定並以 Holm 校正。
5. **只跑一次**：測試結果出來後沒有改題目、沒有重跑；只輸出彙總數字，不輸出逐題結果。

<details>
<summary>RAG 知識庫怎麼做</summary>

| 知識來源 | 內容 |
|---|---|
| `docs/data_dictionary.md` | 欄位意義與代碼表（payment_type、vendor、壅塞費），依 TLC 官方資料字典用自己的話寫 |
| `docs/glossary.md` | 營收、小費率、尖峰時段、雨天門檻、機場、相對時間窗等定義 |
| 值目錄（自動產生） | 從資料庫抽出 265 個區域名稱與 ID、行政區、資料涵蓋月份、payment_type 分布、數值範圍 |
| 範例 SQL | 只用開發題；程式碰到任何 `sealed/` 路徑會直接拒絕，有測試檢查 |

- 檢索用 BM25，加上簡單的詞幹處理（rainy → rain）和欄位名拆字（pu_zone_id → pu / zone / id）。
- 找範例時排除正在問的那一題，以及字詞重疊 ≥ 0.8 的改寫版，避免開發題分數被自己的答案灌水。
- 不用 LLM 的離線檢索評估：從標準答案 SQL 自動標出每題需要的知識點，33 題、45 個知識點，Recall@5 = 0.93、MRR = 0.83。top-k 固定為 5，之後沒有再依開發題結果調整。
</details>

## 資料

- **NYC TLC 黃色計程車**：2023-10～2024-03、2024-10～2025-03 共 12 個月。2025-01-05 起曼哈頓開徵壅塞費。
- **Open-Meteo 每小時天氣**：氣溫、降雨量。
- **NAB nyc_taxi**：有人工標註異常時段的紐約計程車需求序列，用來驗證異常偵測。
- 資料都在執行時從官方網址下載，不隨本專案散布。

ETL 跑完的結果：原始 4,214 萬筆，清洗後 4,011 萬筆，203 萬筆進隔離區。最常見的原因是距離 ≤ 0（約 103 萬筆）和負金額（約 102 萬筆）。乘客數缺值的 498 萬筆不刪，補成 1 並加上標記欄位。

資料品質監控在真實資料上抓到的東西：2025-01 那一批，原始檔的平均票價 17.08（前幾批 19.53 ± 0.29）、乘客數缺值率 15.5%（前幾批約 9.8%）、隔離率 6.5%，同時超出範圍；2025-02、03 的隔離率也有 7.6%、7.7%。剛好是壅塞費開徵的月份，資料的分布跟著變了，所以後面的壅塞費分析要特別小心。108 次發布後檢查中有 6 次沒過，都是「補值的乘客數超過 10%」。

## 成果

![測試結果](docs/img/results.png)

### 查詢引擎與資料佈局

同一台電腦（i7-13620H、16 GB RAM），所有引擎設定相同的 16 執行緒預算（實際能平行多少各自不同），每格在新的行程裡跑，載入和查詢分開計時，取 5 次中位數。記憶體峰值是相對於載入套件後的 RSS 增量：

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

<details>
<summary>索引與 join 順序</summary>

| 1,000 萬筆 | 沒有索引 | 有索引 |
|---|---|---|
| DuckDB 用 trip_id 查單筆（ART 索引，500 次平均） | 3.81 ms | 0.61 ms |
| PostgreSQL 用 trip_id 查單筆（B-tree，200 次平均） | 82.8 ms | 0.47 ms |
| PostgreSQL 查一天（B-tree） | 362.5 ms | 9.4 ms |

先 join 再聚合 26.6 ms，先聚合再 join 23.0 ms，差別不大，DuckDB 的優化器已經處理掉大部分。原始資料：`results/engines.json`、`results/layout.json`。
</details>

### Text-to-SQL（封存測試集，70 題，只跑一次）

模型 gemini-3.5-flash-lite，每題 1 次。因為每日請求上限，最終測試和後來的補跑分在三個 Google API 專案的額度跑完（同一個模型、同樣設定）：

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

- 兩個事先指定的比較都不顯著。以 McNemar（α = 0.05、檢定力 0.8）估計，若約 20% 的題目兩個系統一對一錯，70 題大約只能偵測 15 個百分點以上的差距，所以這是「沒有證據顯示有差」，不是「證明一樣」。
- agent 擅長要查實際值的題目（區域名稱、代碼）：8/8，zero-shot 5/8。但相對時間的題目（「最近 7 天」這類）在完整資料庫上 8/8 都對，換成其他資料庫版本只剩 5/8。一個可能的原因是 agent 把查到的日期寫死在 SQL 裡；為了不讓測試題外洩，沒有逐題看 SQL，這是根據跨資料庫版本的正確率差異提出的假設，還沒驗證。
- agent + RAG 工具只有 40% 的題目查了文件、4.3% 查了範例，多數時候直接查資料庫。
- 成本：agent 的延遲約是 zero-shot 的 7.6 倍、輸入 tokens 約 16 倍，換來不顯著的 7 點。
- zero-shot + RAG 原本因為 API 額度限制沒有排進測試，看過其他結果後才用同一份凍結程式補跑（雜湊值補跑前重新比對過），所以只當參考，不算在事先指定的比較裡；和兩個主要比較一起做 Holm 校正，p 會變成約 0.12。「一定讓模型看到文件」比「給工具讓它自己決定查不查」好，這只是假設，要用新的一批測試題才能確認。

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

原始資料：`results/text2sql_final.json`、`results/text2sql_dev_check.json`。
</details>

### 真實資料的分析結果

| 問題 | 結果 |
|---|---|
| 下雨會不會讓計程車變多 | 直接比較雨天和晴天：每小時 4,662 對 4,568 趟（p = 0.28），但這會被「什麼時段下雨」干擾。控制小時 × 星期 × 年月、假日、氣溫後，主規格 +3.1%（95% CI −0.9%～+7.4%），6 個規格只有 2 個顯著，總效果不穩定。但短程（< 2 英里）+5.6%、長程 0.0%，兩者相差 0.055 log points，6 個規格都顯著（p < 0.001） |
| 壅塞費的影響（DiD） | 收費區相對對照區 +2.7%（95% CI −5.4%～+11.1%），不顯著；安慰劑檢定通過 |
| 壅塞費的影響（加前一年同期的三重差分） | 跨年安慰劑檢定失敗，**無法識別**。估計值 +4.0% 只列出來參考 |
| 需求有沒有結構性改變 | 和前一年同一星期幾比較，最大的斷點（2024-11-25，+1.2%）不顯著（p = 0.58） |
| 哪裡每小時營收最高 | JFK 機場每個有載客的小時約 16,600 美元，比第二名 LaGuardia 高，配對檢定 p < 0.001 |
| 異常需求 | 98.5 萬個「區域 × 小時」，FDR 1% 下 3,507 個異常；不做多重比較校正會有 19,997 個 |
| 異常偵測驗證（NAB） | 5 個標註的異常時段全部抓到，precision 0.67、F1 0.80 |

哪些區域算「收費區」：資料裡沒有區域和收費範圍的對照表，所以只看起點和終點在同一區的行程，這種行程只有在區域位於收費範圍內才會被收費，比例會接近 1 或 0。這樣分出 37 個收費區、132 個對照區，開徵後收費區有 99% 的行程被收費、對照區 31%（對照區的行程進入收費範圍才收），可以當作分組正確的檢查。

<details>
<summary>過程中修正過的地方</summary>

- 壅塞費 DiD 第一版得到 −31%。回頭看原始總量（收費區 +3.1%、對照區 +5.1%），發現是每個區域權重相同、被很多小區域主導造成的，改成依流量加權。未加權的版本仍留在結果裡當對照（目前資料是 −29.4%）。
- 第二版用「所有行程的收費比例」決定哪些區域算收費區，但這個比例本身會被政策影響，安慰劑檢定失敗；改成上面「同一區上下車」的做法後通過。
- 雨天效果用 6 個月資料是 +7.7%（顯著），12 個月變成 +3.1%（不顯著）。兩個都列出，以 12 個月為主；主規格是看過兩個結果後才指定的。
- 只有一年資料時，冬天的需求下降被誤判成 −11% 的結構性改變；有兩年資料後改成年增率。
- NAB 的 precision 原本只有 0.10，改用負二項分佈的變異數後到 0.67。這個修改是在看過第一次 NAB 結果後才加的，所以 NAB 不算完全沒碰過的驗證集。

原始資料：`results/analyses.json`、`results/nab.json`。
</details>

## 網頁介面

FastAPI + 原生 JavaScript，沒有建置步驟：

- 資料來源、ETL 執行紀錄、隔離區、資料品質告警、OpenLineage 事件
- SQL 編輯器（只允許單一 SELECT，有逾時和列數上限）、EXPLAIN ANALYZE
- 分析結果：每個分析的所有規格、主規格與理由、安慰劑檢定
- 資料清洗：上傳任何 CSV / Parquet，自動偵測編碼（含 Big5）、日期格式（含民國年）、歐式數字，建議清洗規則，也會檢查目標洩漏、類別不平衡、訓練與測試資料分布差異；原檔不動
- AI 分析師：Claude 或 Gemini 透過工具查詢資料庫，回答中的每個數字都要對得上某次查詢的結果，對不上的會標出來（數字對得上不代表解讀一定正確）

使用者和 agent 寫的 SQL 都先用 DuckDB 的解析器檢查，只允許單一 SELECT / EXPLAIN；資料庫連線關掉外部存取，讀檔只能在資料目錄裡。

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

## 測試

45 個測試，全部離線、不呼叫真的 LLM：ETL（清洗後加隔離區等於原始資料、增量載入）、SQL 只能讀取和檔案存取限制、各個分析能找回合成資料裡埋好的效果（包含 DiD 和三重差分）、test-suite 能抓到寫死答案的 SQL、wild cluster bootstrap、agent 的工具迴圈（用假的 LLM client）、429 重試與每日額度停止、評估中斷後從斷點繼續、RAG 不會讀到封存資料，以及資料清洗的各種髒資料（Big5、混合日期格式、民國年、歐式數字、100 萬列的記憶體測試）。

## 我學到的

- 資料怎麼存比選哪個引擎更有感：同一個 DuckDB，只是依時間排序，單日查詢就從 49.5 ms 變 7.2 ms；但分得太細（每天一個分區）又會變慢。
- 統計結果第一次跑出來不一定對。壅塞費的 −31% 看起來很像一個結論，回頭看原始總量才發現是權重的問題；處理組的定義也會不小心用到受政策影響的變數。現在我會先看原始數字、再跑安慰劑檢定，最後才看迴歸係數。
- 「agent 比較強」需要證明。第一輪題目太簡單分不出差異，換成封存測試集後 agent 高 7 點但不顯著，成本卻高很多；反而是把文件直接放進提示的簡單做法表現最好（雖然只是探索性結果）。
- 測試題封存、程式凍結、事先指定比較，這些做法會限制自己能調整的空間，但也讓最後的數字比較能相信。

## 限制

- 只有一座城市、一年份的資料；觀察到的是「完成的行程」，等於需求和司機供給取小的那個，不是真正的需求。
- 壅塞費兩個方法都無法確定效果，兩個冬天之間還有其他差異（觀光恢復、和 Uber 等平台的競爭）。收費區是從收費紀錄推出來的，沒有和官方的收費範圍地圖比對。
- Text-to-SQL 只測了一個模型、70 題、每題 1 次；題目由 Claude 撰寫，可能和真實使用者的問法不同。
- 測試題的標準答案經過自動驗證和作者檢查，沒有獨立的人工審查。
- 封存測試集不公開（之後還要用來測新版本），外部無法逐題驗證這 70 題的結果；開發題 70 題和標準 SQL 是公開的（`datascope/bench/questions.yaml`），可以用來檢查整個評估流程。
- 這次效能測試沒有用管理員權限清除作業系統的檔案快取，所以「冷啟動」是新行程、但檔案可能已在快取裡。效能結果是描述統計（中位數），沒有做顯著性檢定。

## 重現

Python 3.13，套件版本見 `requirements.txt`。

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
python -m datascope rag-eval                               # 離線檢索評估（不用 API）
python -m datascope validate-gold                          # 檢查標準答案在 4 個資料庫版本上都能跑
python -m datascope bench-c --systems zero_shot,agent --models gemini-3.5-flash-lite
python -m datascope run-plan --plan dev                    # 遇到每日請求上限會等待，之後從斷點繼續
```

封存測試集不公開，`final-report` 只輸出彙總數字。資料預設放在 `~/datascope-data`，用 `DATASCOPE_DATA_DIR` 可以改到其他磁碟。

主要程式：`datascope/etl/pipeline.py`（ETL 與資料品質）、`engine/analyses.py`、`engine/stats.py`（統計方法）、`bench/perf.py`、`bench/optimize.py`（效能實驗）、`bench/text2sql_eval.py`（test-suite 評估）、`agent/`（agent、RAG、LLM 介面）、`cleaning.py`（通用資料清洗）、`web/`（網頁）。

## 資料來源與參考文獻

- NYC Taxi & Limousine Commission. *TLC Trip Record Data*（NYC Open Data 使用條款）
- Open-Meteo Historical Weather API（CC BY 4.0，Weather data by Open-Meteo.com）
- Lavin, A., & Ahmad, S. (2015). Evaluating real-time anomaly detection algorithms – the Numenta Anomaly Benchmark. *IEEE ICMLA*.（NAB 資料為 AGPL-3.0，執行時下載）
- Zhong, R., Yu, T., & Klein, D. (2020). Semantic evaluation for text-to-SQL with distilled test suites. *EMNLP*.
- Schelter, S., et al. (2018). Automating large-scale data quality verification. *PVLDB*, 11(12), 1781–1794.
- Raasveldt, M., et al. (2018). Fair benchmarking considered difficult: Common pitfalls in database performance testing. *DBTest*.
- Cameron, A. C., Gelbach, J. B., & Miller, D. L. (2008). Bootstrap-based improvements for inference with clustered errors. *Review of Economics and Statistics*, 90(3), 414–427.
- Benjamini, Y., & Hochberg, Y. (1995). Controlling the false discovery rate. *Journal of the Royal Statistical Society B*, 57(1), 289–300.
- Brodeur, A., & Nield, K. (2018). An empirical analysis of taxi, Lyft and Uber rides: Evidence from weather shocks in NYC. *Journal of Economic Behavior & Organization*, 152, 1–16.
