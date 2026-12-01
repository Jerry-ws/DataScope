"""README 的結果圖。讀 results/ 裡的結果檔，不重跑任何實驗。

    python scripts/plot_readme.py                 # docs/img/results.png（中文）
    python scripts/plot_readme.py en              # docs/img/results_en.png
"""
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "results"
BLUE, GRAY, LIGHT = "#2c6db2", "#a2aebf", "#d3d9e2"
EN = len(sys.argv) > 1 and sys.argv[1] == "en"

T = {
    "engine": ("40M rows, join + aggregate (s, lower is better)", "4,000 萬筆、join + 聚合（秒，越低越好）"),
    "layout": ("One-day filter on 10M rows (ms, lower is better)", "1,000 萬筆、查一天的資料（毫秒，越低越好）"),
    "t2s": ("Text-to-SQL strict accuracy, 70 sealed questions\n(%, higher is better, axis starts at 50)",
            "Text-to-SQL 嚴格正確率，封存 70 題\n（%，越高越好，縱軸從 50 起）"),
    "layouts": (["unsorted", "sorted by\ntime", "monthly\npartitions", "daily\npartitions"],
                ["未排序", "依時間\n排序", "月分區\n+ 排序", "日分區"]),
    "systems": (["zero-shot", "agent", "agent\n+ RAG tools", "zero-shot\n+ RAG*"],
                ["zero-shot", "agent", "agent\n+ RAG 工具", "zero-shot\n+ RAG*"]),
    "note": ("Blue: what DataScope uses\nGray: alternatives\n\nEngines: same machine, 16 threads,\n"
             "load timed separately, median of 5\n\nText-to-SQL: gemini-3.5-flash-lite,\n"
             "error bars = 95% Wilson CI\n* run after the main results; exploratory",
             "藍色：DataScope 採用的做法\n灰色：其他做法\n\n引擎：同一台電腦、16 執行緒，\n"
             "載入另計，取 5 次中位數\n\nText-to-SQL：gemini-3.5-flash-lite，\n"
             "誤差線 = 95% Wilson 信賴區間\n* 看過主要結果後才補跑，只當參考"),
}


def t(key):
    return T[key][0] if EN else T[key][1]


def main():
    plt.rcParams["font.family"] = ["Microsoft JhengHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    fig, ax = plt.subplots(2, 2, figsize=(12, 8.2))

    # 1) engines, 40M rows, Q3 join + aggregate, warm median
    eng = json.loads((RES / "engines.json").read_text(encoding="utf-8"))["results"]
    q3 = {r["engine"]: r["warm_median_s"] for r in eng if r["rows"] == 40_000_000 and r["query"] == "Q3_join_agg"}
    names = ["duckdb", "polars", "postgres", "pandas"]
    labels = ["DuckDB", "Polars", "PostgreSQL", "Pandas"]
    vals = [q3[n] for n in names]
    a = ax[0, 0]
    a.bar(labels, vals, color=[BLUE, GRAY, GRAY, GRAY])
    for i, v in enumerate(vals):
        a.text(i, v, f"{v:.2f}", ha="center", va="bottom", fontsize=10)
    a.set_title(t("engine"))

    # 2) data layout, one-day filter
    lay = json.loads((RES / "layout.json").read_text(encoding="utf-8"))["sections"]
    b2 = {r["variant"]: r["median_ms"] for s in lay if s["id"] == "B2" for r in s["rows"] if r["query"] == "1-day filter"}
    keys = ["unsorted file", "sorted by pickup_at", "Hive by month, sorted", "Hive by day"]
    vals = [b2[k] for k in keys]
    a = ax[0, 1]
    a.bar(t("layouts"), vals, color=[GRAY, GRAY, BLUE, GRAY])
    for i, v in enumerate(vals):
        a.text(i, v, f"{v:.1f}", ha="center", va="bottom", fontsize=10)
    a.set_title(t("layout"))

    # 3) Text-to-SQL, sealed test
    fr = json.loads((RES / "text2sql_final.json").read_text(encoding="utf-8"))
    ov, bf = fr["overall"], fr["exploratory_backfill"]
    acc = [ov["zero_shot"]["ts_accuracy"], ov["agent"]["ts_accuracy"], ov["agent_rag"]["ts_accuracy"], bf["ts_accuracy"]]
    ci = [ov["zero_shot"]["ts_ci95_wilson"], ov["agent"]["ts_ci95_wilson"], ov["agent_rag"]["ts_ci95_wilson"],
          bf["ts_ci95_wilson"]]
    acc = [100 * x for x in acc]
    err = [[acc[i] - 100 * ci[i][0] for i in range(4)], [100 * ci[i][1] - acc[i] for i in range(4)]]
    a = ax[1, 0]
    a.bar(t("systems"), acc, color=[GRAY, GRAY, GRAY, LIGHT], yerr=err, capsize=4, ecolor="#555555")
    for i, v in enumerate(acc):
        a.text(i + 0.08, v + 0.6, f"{v:.1f}", ha="left", va="bottom", fontsize=10)
    a.set_ylim(50, 100)
    a.set_title(t("t2s"))

    # 4) note
    a = ax[1, 1]
    a.axis("off")
    a.text(0.05, 0.5, t("note"), va="center", fontsize=12, linespacing=1.4)

    fig.tight_layout()
    out = ROOT / "docs" / "img" / ("results_en.png" if EN else "results.png")
    fig.savefig(out, dpi=110)
    print(out)


if __name__ == "__main__":
    main()
