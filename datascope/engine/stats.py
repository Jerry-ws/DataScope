"""Statistical building blocks (numpy/scipy) used by the analyses and the AI analyst."""
from __future__ import annotations

import numpy as np
from scipy import stats as st


def mean_ci(x, conf: float = 0.95) -> dict:
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    n = len(x)
    m = float(x.mean()) if n else float("nan")
    if n < 2:
        return {"mean": m, "ci_low": None, "ci_high": None, "n": n}
    se = x.std(ddof=1) / np.sqrt(n)
    h = se * st.t.ppf((1 + conf) / 2, n - 1)
    return {"mean": m, "ci_low": m - h, "ci_high": m + h, "n": n}


def welch_t(a, b) -> dict:
    """Two-sample Welch t-test with Cohen's d and a CI for the mean difference."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    t, p = st.ttest_ind(a, b, equal_var=False)
    va, vb = a.var(ddof=1) / len(a), b.var(ddof=1) / len(b)
    df = (va + vb) ** 2 / (va ** 2 / (len(a) - 1) + vb ** 2 / (len(b) - 1))
    diff = a.mean() - b.mean()
    h = st.t.ppf(0.975, df) * np.sqrt(va + vb)
    pooled = np.sqrt(((len(a) - 1) * a.var(ddof=1) + (len(b) - 1) * b.var(ddof=1)) / (len(a) + len(b) - 2))
    return {"test": "Welch two-sample t-test", "t": float(t), "df": float(df), "p_value": float(p),
            "mean_a": float(a.mean()), "mean_b": float(b.mean()), "diff": float(diff),
            "diff_ci95": [float(diff - h), float(diff + h)], "cohens_d": float(diff / pooled) if pooled else None,
            "n_a": len(a), "n_b": len(b)}


def mann_whitney(a, b) -> dict:
    u, p = st.mannwhitneyu(a, b, alternative="two-sided")
    n1, n2 = len(a), len(b)
    return {"test": "Mann-Whitney U", "u": float(u), "p_value": float(p),
            "rank_biserial": float(1 - 2 * u / (n1 * n2))}


def permutation_test(a, b, n_perm: int = 5000, seed: int = 0) -> dict:
    """Two-sided permutation test on the difference in means (distribution-free)."""
    rng = np.random.default_rng(seed)
    a, b = np.asarray(a, float), np.asarray(b, float)
    obs = a.mean() - b.mean()
    pooled = np.concatenate([a, b])
    na = len(a)
    hits = 0
    for _ in range(n_perm):
        rng.shuffle(pooled)
        if abs(pooled[:na].mean() - pooled[na:].mean()) >= abs(obs):
            hits += 1
    return {"test": "permutation (diff in means)", "observed_diff": float(obs),
            "p_value": (hits + 1) / (n_perm + 1), "n_perm": n_perm}


def bootstrap_ci(x, stat=np.mean, n_boot: int = 2000, conf: float = 0.95, seed: int = 0) -> list[float]:
    rng = np.random.default_rng(seed)
    x = np.asarray(x, float)
    boots = np.array([stat(rng.choice(x, len(x), replace=True)) for _ in range(n_boot)])
    lo, hi = np.percentile(boots, [(1 - conf) / 2 * 100, (1 + conf) / 2 * 100])
    return [float(lo), float(hi)]


def correlation(x, y) -> dict:
    x, y = np.asarray(x, float), np.asarray(y, float)
    r, p = st.pearsonr(x, y)
    rho, sp = st.spearmanr(x, y)
    n = len(x)
    z, se = np.arctanh(r), 1 / np.sqrt(n - 3)
    return {"pearson_r": float(r), "pearson_p": float(p), "pearson_ci95": [float(np.tanh(z - 1.96 * se)),
            float(np.tanh(z + 1.96 * se))], "spearman_rho": float(rho), "spearman_p": float(sp), "n": n}


def ols(y, X: dict) -> dict:
    """OLS with intercept; X is {name: column}. Returns coefficients, SE, t, p, R^2."""
    names = ["intercept", *X]
    A = np.column_stack([np.ones(len(y)), *[np.asarray(v, float) for v in X.values()]])
    y = np.asarray(y, float)
    beta, *_ = np.linalg.lstsq(A, y, rcond=None)
    resid = y - A @ beta
    n, k = A.shape
    sigma2 = resid @ resid / (n - k)
    cov = sigma2 * np.linalg.pinv(A.T @ A)
    se = np.sqrt(np.diag(cov))
    tvals = beta / se
    p = 2 * st.t.sf(np.abs(tvals), n - k)
    r2 = 1 - (resid @ resid) / ((y - y.mean()) @ (y - y.mean()))
    return {"r2": float(r2), "n": n, "coef": {nm: {"estimate": float(b), "se": float(s), "t": float(t), "p": float(pp)}
                                            for nm, b, s, t, pp in zip(names, beta, se, tvals, p)}}


def robust_z(x) -> np.ndarray:
    """(x - median) / (1.4826 * MAD); robust to the outliers we are trying to find."""
    x = np.asarray(x, float)
    med = np.median(x)
    mad = np.median(np.abs(x - med)) * 1.4826
    return (x - med) / (mad if mad > 0 else (x.std() or 1.0))


def cusum_change_point(x) -> dict:
    """Single mean-shift change point via CUSUM; significance by permutation of the max statistic."""
    x = np.asarray(x, float)
    n = len(x)
    def stat(v):
        s = np.cumsum(v - v.mean())
        return int(np.argmax(np.abs(s))), float(np.max(np.abs(s)))
    idx, obs = stat(x)
    rng = np.random.default_rng(0)
    hits = sum(stat(rng.permutation(x))[1] >= obs for _ in range(1000))
    return {"index": idx + 1, "statistic": obs, "p_value": (hits + 1) / 1001, "n": n}


def fmt_p(p: float) -> str:
    return "< 0.001" if p < 0.001 else f"{p:.3f}"


def ols_cluster(y, X: np.ndarray, names: list[str], clusters=None, keep: list[str] | None = None) -> dict:
    """OLS (X must include an intercept column) with CR1 cluster-robust standard errors.

    `keep` limits the returned coefficients (fixed-effect dummies are usually not of interest)."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    n, k = X.shape
    XtX_inv = np.linalg.pinv(X.T @ X)
    beta = XtX_inv @ X.T @ y
    u = y - X @ beta
    if clusters is None:
        meat = (X * u[:, None]).T @ (X * u[:, None])
        g, corr = n, n / max(n - k, 1)
    else:
        clusters = np.asarray(clusters)
        uniq, inv = np.unique(clusters, return_inverse=True)
        g = len(uniq)
        S = np.zeros((g, k))
        np.add.at(S, inv, X * u[:, None])
        meat = S.T @ S
        corr = g / (g - 1) * (n - 1) / max(n - k, 1)
    V = corr * XtX_inv @ meat @ XtX_inv
    se = np.sqrt(np.clip(np.diag(V), 0, None))
    dof = (g - 1) if clusters is not None else (n - k)
    tvals = np.divide(beta, se, out=np.zeros_like(beta), where=se > 0)
    p = 2 * st.t.sf(np.abs(tvals), dof)
    crit = st.t.ppf(0.975, dof)
    r2 = 1 - (u @ u) / ((y - y.mean()) @ (y - y.mean()))
    idx = [names.index(nm) for nm in (keep or names)]
    return {"n": n, "k": k, "clusters": g if clusters is not None else None, "r2": float(r2),
            "se_type": "CR1 cluster-robust" if clusters is not None else "HC1 robust",
            "coef": {names[i]: {"estimate": float(beta[i]), "se": float(se[i]), "t": float(tvals[i]),
                                "p": float(p[i]), "ci95": [float(beta[i] - crit * se[i]), float(beta[i] + crit * se[i])]}
                     for i in idx}}


def benjamini_hochberg(pvals, q: float = 0.05) -> tuple[np.ndarray, np.ndarray]:
    """Returns (reject mask, BH-adjusted q-values) controlling the false discovery rate at level q."""
    p = np.asarray(pvals, float)
    m = len(p)
    if m == 0:
        return np.array([], bool), np.array([])
    order = np.argsort(p)
    ranked = p[order] * m / np.arange(1, m + 1)
    qv = np.minimum.accumulate(ranked[::-1])[::-1]
    out = np.empty(m)
    out[order] = np.clip(qv, 0, 1)
    return out <= q, out


def wilson_ci(successes: int, n: int, conf: float = 0.95) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    z = st.norm.ppf((1 + conf) / 2)
    ph = successes / n
    den = 1 + z * z / n
    centre = (ph + z * z / (2 * n)) / den
    half = z * np.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return [float(centre - half), float(centre + half)]


def pelt_change_points(x, min_size: int = 7, pen_scale: float = 3.0) -> dict:
    """PELT (Killick, Fearnhead & Eckley 2012) via `ruptures`, L2 cost, penalty pen_scale * sigma^2 * log(n).

    sigma is estimated robustly from deviations around a 7-day rolling median."""
    import ruptures as rpt
    x = np.asarray(x, float)
    n = len(x)
    # noise scale from deviations around a centred 7-day rolling median: robust to level shifts and, unlike
    # first differences, not biased low by positive autocorrelation in daily series
    import pandas as pd
    smooth = pd.Series(x).rolling(7, center=True, min_periods=1).median().to_numpy()
    resid = x - smooth
    sigma = np.median(np.abs(resid - np.median(resid))) * 1.4826
    sigma = sigma if sigma > 0 else (x.std() or 1.0)
    pen = pen_scale * sigma ** 2 * np.log(n)
    bkps = rpt.Pelt(model="l2", min_size=min_size, jump=1).fit(x.reshape(-1, 1)).predict(pen=pen)
    cps = [b for b in bkps if b < n]
    return {"method": "PELT (ruptures, L2 cost)", "change_points": cps, "penalty": float(pen), "sigma": float(sigma),
            "segments": [{"start": a, "end": b, "mean": float(x[a:b].mean())} for a, b in zip([0] + cps, cps + [n])]}


def wild_cluster_bootstrap(y, X, names: list[str], target: str, clusters, B: int = 999, seed: int = 0,
                           weights: str | None = None) -> dict:
    """Wild cluster bootstrap for one coefficient (Cameron, Gelbach & Miller 2008, REStat).

    The other regressors (fixed effects, controls) are partialled out once (Frisch-Waugh-Lovell), so each
    replication is a scalar regression. p-value: restricted wild bootstrap-t (H0: beta = 0 imposed);
    95% CI: unrestricted wild bootstrap-t (percentile-t). Rademacher weights, or Webb's 6-point weights when
    there are fewer than 12 clusters (Rademacher has too few distinct draws then)."""
    y = np.asarray(y, float)
    X = np.asarray(X, float)
    j = names.index(target)
    x = X[:, j]
    Z = np.delete(X, j, axis=1)
    coef_y, *_ = np.linalg.lstsq(Z, y, rcond=None)
    coef_x, *_ = np.linalg.lstsq(Z, x, rcond=None)
    ry, rx = y - Z @ coef_y, x - Z @ coef_x
    n, k = X.shape
    uniq, inv = np.unique(np.asarray(clusters), return_inverse=True)
    G = len(uniq)
    corr = G / (G - 1) * (n - 1) / max(n - k, 1)
    sxx = rx @ rx

    def beta_se(yy):
        b = (rx @ yy) / sxx
        u = yy - rx * b
        s = np.zeros(G)
        np.add.at(s, inv, rx * u)
        return b, np.sqrt(corr * (s @ s)) / sxx

    b_hat, se_hat = beta_se(ry)
    t_hat = b_hat / se_hat if se_hat > 0 else 0.0
    u_unres = ry - rx * b_hat
    u_res = ry                                   # residuals with beta = 0 imposed
    scheme = weights or ("webb" if G < 12 else "rademacher")
    rng = np.random.default_rng(seed)
    webb = np.array([-np.sqrt(1.5), -1.0, -np.sqrt(0.5), np.sqrt(0.5), 1.0, np.sqrt(1.5)])
    t_res, t_unres = np.empty(B), np.empty(B)
    for i in range(B):
        v = (rng.choice([-1.0, 1.0], G) if scheme == "rademacher" else rng.choice(webb, G))[inv]
        b0, s0 = beta_se(u_res * v)
        t_res[i] = b0 / s0 if s0 > 0 else 0.0
        b1, s1 = beta_se(rx * b_hat + u_unres * v)
        t_unres[i] = (b1 - b_hat) / s1 if s1 > 0 else 0.0
    p = float((np.sum(np.abs(t_res) >= abs(t_hat)) + 1) / (B + 1))
    q_lo, q_hi = np.percentile(t_unres, [2.5, 97.5])
    return {"method": f"wild cluster bootstrap-t ({scheme}, B={B}, G={G})", "estimate": float(b_hat),
            "se_cr1": float(se_hat), "p": p, "ci95": [float(b_hat - q_hi * se_hat), float(b_hat - q_lo * se_hat)]}
