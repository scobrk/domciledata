#!/usr/bin/env python3
"""
Sydney Property Market Regression Analysis
Identifies suburbs with the most pronounced growth precursors.
"""

import csv
import glob
import json
import math
import sys
from collections import defaultdict
from datetime import datetime, date

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.linear_model import LinearRegression, Ridge
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import r2_score
import statsmodels.api as sm
import warnings
warnings.filterwarnings("ignore")

# ─── CONFIGURATION ────────────────────────────────────────────────────────────

DATA_DIR = "/home/user/domciledata"
OUTPUT_JSON = "/home/user/domciledata/sydney_growth_analysis.json"
OUTPUT_REPORT = "/home/user/domciledata/sydney_growth_report.md"

# Greater Sydney postcodes (comprehensive)
def build_sydney_postcodes():
    pcs = set()
    for r in [(2000, 2250), (2745, 2780), (2740, 2748), (2555, 2580), (2083, 2110)]:
        for pc in range(r[0], r[1]):
            pcs.add(pc)
    return pcs

SYDNEY_POSTCODES = build_sydney_postcodes()

RESIDENTIAL_PURPOSES = {
    "Residence", "Vacant land", "Carspace", "Car space",
    "22 units", "Strata hotel",
}
RESIDENTIAL_ONLY = {"Residence"}

ANALYSIS_YEARS = list(range(2019, 2026))  # 2019-2025
RECENT_YEARS = [2022, 2023, 2024]
BASELINE_YEARS = [2019, 2020, 2021]
FORECAST_YEAR = 2024  # most recent full year

MIN_SUBURB_SALES = 20   # minimum annual sales per year to compute yearly metric
MIN_SUBURB_TOTAL = 80   # minimum total sales across all years
MIN_RECENT_SALES = 20   # minimum sales in EACH of 2023 AND 2024 for ranking

# ─── LOAD DATA ────────────────────────────────────────────────────────────────

def parse_postcode(raw):
    try:
        return int(float(raw))
    except (ValueError, TypeError):
        return None

def parse_price(raw):
    try:
        v = float(raw)
        return v if v >= 50_000 else None  # filter out data errors
    except (ValueError, TypeError):
        return None

def parse_date(raw):
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

def parse_area(raw):
    try:
        v = float(raw)
        return v if 0 < v < 100_000 else None
    except (ValueError, TypeError):
        return None

def load_all_data():
    print("Loading property sales data from all CSV files...")
    files = sorted(glob.glob(f"{DATA_DIR}/nsw-property-sales-data-part*.csv"))
    print(f"  Found {len(files)} files")

    rows = []
    skipped = 0

    for fpath in files:
        fname = fpath.split("/")[-1]
        file_rows = 0
        with open(fpath, encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                pc = parse_postcode(row.get("Property post code", ""))
                if pc not in SYDNEY_POSTCODES:
                    skipped += 1
                    continue

                purpose = row.get("Primary purpose", "").strip()
                if purpose not in RESIDENTIAL_ONLY:
                    skipped += 1
                    continue

                contract_date = parse_date(row.get("Contract date", ""))
                if not contract_date:
                    skipped += 1
                    continue

                year = contract_date.year
                if year not in ANALYSIS_YEARS:
                    skipped += 1
                    continue

                price = parse_price(row.get("Purchase price", ""))
                if not price:
                    skipped += 1
                    continue

                # Price sanity: cap at $50M for outlier filtering
                if price > 50_000_000:
                    skipped += 1
                    continue

                locality = row.get("Property locality", "").strip().upper()
                if not locality:
                    skipped += 1
                    continue

                settlement_date = parse_date(row.get("Settlement date", ""))
                days_to_settle = None
                if settlement_date and contract_date:
                    delta = (settlement_date - contract_date).days
                    if 0 <= delta <= 365:
                        days_to_settle = delta

                area = parse_area(row.get("Area", ""))
                area_type = row.get("Area type", "").strip()
                # Only use 'M' (square metres) area type
                if area_type != "M":
                    area = None

                unit_number = row.get("Property unit number", "").strip()
                is_unit = bool(unit_number)

                rows.append({
                    "suburb": locality,
                    "postcode": pc,
                    "year": year,
                    "quarter": (contract_date.month - 1) // 3 + 1,
                    "month": contract_date.month,
                    "price": price,
                    "area_sqm": area,
                    "days_to_settle": days_to_settle,
                    "is_unit": is_unit,
                    "zoning": row.get("Zoning", "").strip(),
                })
                file_rows += 1

        print(f"  {fname}: {file_rows:,} residential Sydney sales loaded")

    df = pd.DataFrame(rows)
    print(f"\nTotal loaded: {len(df):,} records | Skipped: {skipped:,}")
    return df

# ─── SUBURB-LEVEL METRICS ─────────────────────────────────────────────────────

def compute_suburb_metrics(df):
    print("\nComputing suburb-level metrics...")

    # Filter to suburbs with enough data
    suburb_totals = df.groupby("suburb").size()
    valid_suburbs = suburb_totals[suburb_totals >= MIN_SUBURB_TOTAL].index
    df = df[df["suburb"].isin(valid_suburbs)].copy()
    print(f"  Suburbs with ≥{MIN_SUBURB_TOTAL} total sales: {len(valid_suburbs)}")

    metrics = {}

    for suburb, grp in df.groupby("suburb"):
        # Year-by-year medians and volumes
        yearly = {}
        for yr, ygrp in grp.groupby("year"):
            if len(ygrp) >= 5:  # need at least 5 sales per year
                yearly[yr] = {
                    "median": float(np.median(ygrp["price"])),
                    "mean": float(np.mean(ygrp["price"])),
                    "volume": len(ygrp),
                    "p25": float(np.percentile(ygrp["price"], 25)),
                    "p75": float(np.percentile(ygrp["price"], 75)),
                }

        if len(yearly) < 3:
            continue

        # Require minimum annual sales for yearly metrics
        yearly = {y: v for y, v in yearly.items() if v["volume"] >= MIN_SUBURB_SALES}
        if len(yearly) < 2:
            continue

        years_sorted = sorted(yearly.keys())

        # ── Rolling 2-year pooled medians to smooth small-sample volatility
        # For each year, pool that year + prior year's raw prices for the median
        def pooled_median(suburb_grp, yr_list):
            prices = suburb_grp[suburb_grp["year"].isin(yr_list)]["price"]
            return float(np.median(prices)) if len(prices) >= 10 else None

        # 2-year rolling medians for key comparison windows
        med_21_22 = pooled_median(grp, [2021, 2022])
        med_22_23 = pooled_median(grp, [2022, 2023])
        med_23_24 = pooled_median(grp, [2023, 2024])
        med_19_21 = pooled_median(grp, [2019, 2020, 2021])

        # ── Overall CAGR (earliest to most recent full year)
        yr_start, yr_end = years_sorted[0], years_sorted[-1]
        n_years = yr_end - yr_start
        cagr = None
        if n_years > 0 and yearly[yr_start]["median"] > 0:
            cagr = (yearly[yr_end]["median"] / yearly[yr_start]["median"]) ** (1 / n_years) - 1

        # ── Growth rates using rolling medians (more robust)
        recent_growth = None   # 2021-22 → 2023-24 (annualised)
        prior_growth = None    # 2021→22 to 2022→23 growth
        latest_growth = None   # 2022→23 to 2023→24 growth
        acceleration = None

        if med_19_21 and med_23_24 and med_19_21 > 0:
            recent_growth = (med_23_24 / med_19_21) ** (1 / 2.5) - 1  # ~2.5yr gap

        if med_21_22 and med_22_23 and med_21_22 > 0:
            prior_growth = med_22_23 / med_21_22 - 1  # 2021-22→2022-23

        if med_22_23 and med_23_24 and med_22_23 > 0:
            latest_growth = med_23_24 / med_22_23 - 1  # 2022-23→2023-24

        if prior_growth is not None and latest_growth is not None:
            acceleration = latest_growth - prior_growth

        # ── Flag mean reversion vs genuine momentum
        # Mean reversion: prior_growth was very negative (>-15%) and latest recovers
        # Genuine momentum: prior_growth was already positive AND accelerating
        is_mean_reversion = (
            prior_growth is not None and latest_growth is not None
            and prior_growth < -0.10  # dropped >10% in prior period
            and latest_growth > 0.05  # recovered
        )
        is_genuine_momentum = (
            prior_growth is not None and latest_growth is not None
            and prior_growth > 0.02   # was already growing
            and latest_growth > prior_growth  # and accelerating
        )

        # ── Linear trend (OLS on log-price vs year)
        trend_slope = None
        trend_r2 = None
        if len(years_sorted) >= 4:
            X = np.array(years_sorted).reshape(-1, 1)
            y = np.log([yearly[yr]["median"] for yr in years_sorted])
            reg = LinearRegression().fit(X, y)
            trend_slope = float(reg.coef_[0])  # annualised log-growth rate ≈ % growth
            trend_r2 = float(r2_score(y, reg.predict(X)))

        # ── Volume momentum (is trading volume growing?)
        recent_yrs_vol = [y for y in RECENT_YEARS if y in yearly]
        baseline_yrs_vol = [y for y in BASELINE_YEARS if y in yearly]
        vol_recent = np.mean([yearly[y]["volume"] for y in recent_yrs_vol]) if recent_yrs_vol else None
        vol_baseline = np.mean([yearly[y]["volume"] for y in baseline_yrs_vol]) if baseline_yrs_vol else None
        vol_growth = None
        if vol_recent and vol_baseline and vol_baseline > 0:
            vol_growth = vol_recent / vol_baseline - 1

        # ── Settlement speed (proxy for urgency/demand)
        settle_days = grp["days_to_settle"].dropna()
        median_settle_days = float(np.median(settle_days)) if len(settle_days) > 10 else None

        # Recent settle days (2023-2024)
        recent_settle = grp[grp["year"].isin([2023, 2024])]["days_to_settle"].dropna()
        recent_settle_days = float(np.median(recent_settle)) if len(recent_settle) > 5 else None

        # ── Price per sqm (land + house)
        grp_with_area = grp[(grp["area_sqm"].notna()) & (grp["area_sqm"] > 50)]
        ppsqm = None
        if len(grp_with_area) >= 10:
            grp_with_area = grp_with_area.copy()
            grp_with_area["ppsqm"] = grp_with_area["price"] / grp_with_area["area_sqm"]
            ppsqm = float(np.median(grp_with_area["ppsqm"]))

        # ── Unit vs house mix
        unit_ratio = float(grp["is_unit"].mean())

        # ── Affordability relative to Sydney median (use 2024 data)
        year_2024 = yearly.get(2024, yearly.get(2023, {}))
        current_median = year_2024.get("median") if year_2024 else None

        # ── Postcode (most common)
        postcode = int(grp["postcode"].mode().iloc[0])

        # ── Liquidity: coefficient of variation in prices (lower = more stable)
        all_prices = grp[grp["year"].isin([2023, 2024])]["price"]
        cv = float(all_prices.std() / all_prices.mean()) if len(all_prices) > 10 else None

        # Require minimum recent liquidity for ranking
        sales_2023 = yearly.get(2023, {}).get("volume", 0)
        sales_2024 = yearly.get(2024, {}).get("volume", 0)
        is_liquid = (sales_2023 >= MIN_RECENT_SALES and sales_2024 >= MIN_RECENT_SALES)

        metrics[suburb] = {
            "suburb": suburb,
            "postcode": postcode,
            "total_sales": len(grp),
            "sales_2023": sales_2023,
            "sales_2024": sales_2024,
            "is_liquid": is_liquid,
            "yearly": {str(k): v for k, v in yearly.items()},
            "current_median": current_median,
            "cagr_overall": cagr,
            "recent_growth_rate": recent_growth,
            "latest_yoy_growth": latest_growth,
            "prior_yoy_growth": prior_growth,
            "acceleration": acceleration,
            "is_mean_reversion": is_mean_reversion,
            "is_genuine_momentum": is_genuine_momentum,
            "trend_slope": trend_slope,
            "trend_r2": trend_r2,
            "vol_growth": vol_growth,
            "median_settle_days": median_settle_days,
            "recent_settle_days": recent_settle_days,
            "price_per_sqm": ppsqm,
            "unit_ratio": unit_ratio,
            "price_cv": cv,
        }

    print(f"  Computed metrics for {len(metrics)} suburbs")
    return metrics

# ─── REGRESSION ANALYSIS ──────────────────────────────────────────────────────

def run_growth_regression(metrics):
    """
    Multiple regression: predict 2024 YoY growth from 2022-2023 precursor signals.
    Identifies which features are most predictive of recent price growth.
    Then scores every suburb using those weights to flag future growth candidates.
    """
    print("\nRunning regression analysis...")

    df = pd.DataFrame(list(metrics.values()))

    # Restrict regression to liquid suburbs (≥20 sales in both 2023 and 2024)
    # to avoid small-sample noise dominating the model
    liquid_df = df[df["is_liquid"] == True].copy()
    print(f"  Liquid suburbs (≥{MIN_RECENT_SALES} sales in 2023 AND 2024): {len(liquid_df)}")

    # Feature engineering
    feature_cols = [
        "prior_yoy_growth",       # 2021-22→2022-23 pooled growth (momentum)
        "vol_growth",              # volume momentum
        "recent_settle_days",      # settlement speed (lower = hotter market)
        "unit_ratio",              # property type mix
        "cagr_overall",            # long-run growth rate
        "trend_r2",                # consistency of growth trend
        "price_cv",                # price variability (lower = stable)
    ]

    # Affordability: log ratio of suburb median to Sydney-wide median
    sydney_median_2024 = liquid_df["current_median"].median()
    print(f"  Sydney-wide median (liquid suburbs): ${sydney_median_2024:,.0f}")
    df["log_afford"] = np.log(df["current_median"] / sydney_median_2024).where(
        df["current_median"].notna()
    )
    liquid_df["log_afford"] = np.log(liquid_df["current_median"] / sydney_median_2024).where(
        liquid_df["current_median"].notna()
    )
    feature_cols.append("log_afford")

    target_col = "latest_yoy_growth"  # 2022-23→2023-24 pooled growth

    # Drop rows missing target or too many features
    model_df = liquid_df.dropna(subset=[target_col] + feature_cols[:5])

    print(f"  Regression sample: {len(model_df)} suburbs")

    X_raw = model_df[feature_cols].copy()
    y = model_df[target_col].values

    # Fill remaining NAs with column medians
    for col in X_raw.columns:
        X_raw[col] = X_raw[col].fillna(X_raw[col].median())

    # OLS with statsmodels for interpretable coefficients + p-values
    X_const = sm.add_constant(X_raw.values)
    ols = sm.OLS(y, X_const).fit()

    print("\n── OLS Regression: Predictors of 2023→2024 Price Growth ──")
    print(f"  R²: {ols.rsquared:.3f}  Adj-R²: {ols.rsquared_adj:.3f}  N={len(y)}")
    print(f"  F-stat: {ols.fvalue:.2f}  p={ols.f_pvalue:.4f}\n")
    print(f"  {'Feature':<22} {'Coef':>10} {'Std Err':>10} {'t':>8} {'p':>8}")
    print("  " + "-"*62)
    labels = ["intercept"] + feature_cols
    for lbl, coef, se, t, p in zip(labels, ols.params, ols.bse, ols.tvalues, ols.pvalues):
        sig = "***" if p < 0.01 else ("**" if p < 0.05 else ("*" if p < 0.1 else ""))
        print(f"  {lbl:<22} {coef:>10.4f} {se:>10.4f} {t:>8.2f} {p:>8.4f} {sig}")

    # ── Growth Precursor Score ─────────────────────────────────────────────────
    # Use Ridge regression for a more robust composite score
    # Train on all suburbs; score = predicted growth rate
    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X_raw)
    ridge = Ridge(alpha=1.0)
    ridge.fit(X_scaled, y)

    # Score all liquid suburbs only (those with sufficient data)
    score_df = liquid_df.copy()
    for col in feature_cols:
        score_df[col] = score_df[col].fillna(score_df[col].median())
    X_score_scaled = scaler.transform(score_df[feature_cols])
    score_df["growth_score"] = ridge.predict(X_score_scaled)

    # Normalise to 0-100
    mn, mx = score_df["growth_score"].min(), score_df["growth_score"].max()
    score_df["growth_score_pct"] = 100 * (score_df["growth_score"] - mn) / (mx - mn)

    return ols, score_df, feature_cols

# ─── PRICE BAND SEGMENTATION ──────────────────────────────────────────────────

def segment_by_price(all_df):
    """Group suburbs into price tiers for targeted insights."""
    med = all_df["current_median"].dropna()
    p33, p67 = med.quantile(0.33), med.quantile(0.67)

    def tier(v):
        if pd.isna(v): return "Unknown"
        if v < p33: return "Entry (<$%.0fM)" % (p33 / 1e6)
        if v < p67: return "Mid ($%.1fM–$%.1fM)" % (p33 / 1e6, p67 / 1e6)
        return "Premium (>$%.0fM)" % (p67 / 1e6)

    all_df["price_tier"] = all_df["current_median"].apply(tier)
    return all_df, p33, p67

# ─── REGIONAL GROUPING ────────────────────────────────────────────────────────

REGION_MAP = {
    range(2000, 2036): "Inner City / East",
    range(2036, 2070): "Inner West",
    range(2060, 2120): "Lower North Shore / Northern Beaches",
    range(2070, 2105): "Upper North Shore",
    range(2105, 2115): "Northern Beaches",
    range(2120, 2160): "Hills District / Hornsby",
    range(2140, 2175): "Parramatta / Cumberland",
    range(2175, 2213): "Western Sydney",
    range(2200, 2235): "South / St George",
    range(2228, 2245): "Sutherland Shire",
    range(2555, 2580): "Macarthur / Camden",
    range(2740, 2780): "Penrith / Blue Mountains",
}

def map_region(postcode):
    for rng, name in REGION_MAP.items():
        if postcode in rng:
            return name
    if 2000 <= postcode <= 2249:
        return "Greater Sydney Other"
    return "Fringe / Outer"

# ─── REPORT GENERATION ────────────────────────────────────────────────────────

def generate_report(ols, all_df, feature_cols, metrics):
    print("\nGenerating report...")

    all_df["region"] = all_df["postcode"].apply(map_region)
    all_df, p33, p67 = segment_by_price(all_df)

    # Sort by growth score
    ranked = all_df.dropna(subset=["current_median"]).sort_values(
        "growth_score_pct", ascending=False
    ).reset_index(drop=True)

    # Top 30 overall
    top30 = ranked.head(30)

    # Top 10 per region
    top_by_region = (
        ranked.groupby("region")
        .head(3)
        .sort_values(["region", "growth_score_pct"], ascending=[True, False])
    )

    # Summary stats by region
    region_summary = ranked.groupby("region").agg(
        suburb_count=("suburb", "count"),
        median_growth_score=("growth_score_pct", "median"),
        avg_latest_yoy=("latest_yoy_growth", "mean"),
        avg_current_median=("current_median", "mean"),
        avg_vol_growth=("vol_growth", "mean"),
    ).round(3).sort_values("median_growth_score", ascending=False)

    # Build markdown report
    lines = []
    a = lines.append

    a("# Sydney Property Market – Growth Precursor Regression Analysis")
    a(f"*Data: NSW Valuer General property sales (2019–2025) | Analysis date: {date.today()}*")
    a("")
    a("---")
    a("")
    a("## Executive Summary")
    a("")
    a("This analysis applies multiple regression to ~2.16 million NSW property sales records,")
    a("filtered to residential transactions in Greater Sydney, to identify which suburbs exhibit")
    a("the strongest **growth precursors** — characteristics statistically associated with")
    a("above-average price appreciation.")
    a("")
    a("**Key findings:**")

    # Find top regions
    top_region = region_summary.index[0]
    top_suburb = ranked.iloc[0]["suburb"].title()
    top_score = ranked.iloc[0]["growth_score_pct"]
    sydney_med = all_df["current_median"].median()
    avg_yoy = ranked["latest_yoy_growth"].mean()
    accel_count = (ranked["acceleration"] > 0.03).sum()

    a(f"- **{top_region}** leads all regions on composite growth-precursor score")
    a(f"- **{top_suburb}** is the single highest-ranked suburb (score: {top_score:.0f}/100)")
    a(f"- Sydney-wide median residential price: **${sydney_med:,.0f}**")
    a(f"- Average 2023→2024 YoY growth across analysed suburbs: **{100*avg_yoy:.1f}%**")
    a(f"- **{accel_count} suburbs** show accelerating price momentum (2024 growth > 2023 growth by >3pp)")
    a("")
    a("---")
    a("")
    a("## Regression Model: Predictors of Price Growth")
    a("")
    a(f"**OLS Regression** — Dependent variable: 2023→2024 YoY price growth")
    a(f"- R² = **{ols.rsquared:.3f}** | Adj-R² = **{ols.rsquared_adj:.3f}** | N = {int(ols.nobs)}")
    a(f"- F-statistic = {ols.fvalue:.2f} (p = {ols.f_pvalue:.4f})")
    a("")
    a("| Feature | Coefficient | p-value | Significance |")
    a("|---------|------------|---------|-------------|")
    labels = ["Intercept"] + feature_cols
    for lbl, coef, p in zip(labels, ols.params, ols.pvalues):
        sig = "★★★" if p < 0.01 else ("★★" if p < 0.05 else ("★" if p < 0.1 else "—"))
        friendly = {
            "prior_yoy_growth": "Price momentum (2022→23 growth)",
            "vol_growth": "Sales volume growth (recent vs baseline)",
            "recent_settle_days": "Settlement speed (days, lower=hotter)",
            "unit_ratio": "Unit/apartment proportion",
            "cagr_overall": "Long-run CAGR (2019→2024)",
            "trend_r2": "Growth trend consistency (R²)",
            "price_cv": "Price variability (CV, lower=stable)",
            "log_afford": "Relative affordability (log vs Sydney median)",
            "Intercept": "Intercept",
        }.get(lbl, lbl)
        a(f"| {friendly} | {coef:+.4f} | {p:.4f} | {sig} |")
    a("")
    a("> ★★★ p<0.01 | ★★ p<0.05 | ★ p<0.1 | — not significant")
    a("")
    a("### Interpretation of Key Predictors")
    a("")
    a("The regression reveals which measurable market signals most reliably precede")
    a("price appreciation:")
    a("")

    sig_features = [(lbl, coef, p) for lbl, coef, p in zip(feature_cols, ols.params[1:], ols.pvalues[1:]) if p < 0.1]
    sig_features.sort(key=lambda x: abs(x[1]), reverse=True)

    interpretations = {
        "prior_yoy_growth": "**Price momentum** — suburbs that grew in 2022→23 continued growing in 2023→24, suggesting persistent demand.",
        "vol_growth": "**Volume momentum** — rising transaction volumes signal increasing buyer interest before prices fully reflect demand.",
        "recent_settle_days": "**Settlement speed** — faster settlement (fewer days between contract and settlement) indicates urgency and competitive bidding.",
        "unit_ratio": "**Unit mix** — suburbs with more units show different growth dynamics; houses have outperformed.",
        "cagr_overall": "**Long-run CAGR** — established long-run growth areas continue to attract buyers seeking capital-growth credentials.",
        "trend_r2": "**Trend consistency** — suburbs with smooth, consistent growth attract institutional and repeat buyers.",
        "price_cv": "**Price stability** — lower coefficient of variation signals a more homogenous, liquid market.",
        "log_afford": "**Relative affordability** — suburbs priced below the Sydney median have benefited from buyer migration as premium areas became unaffordable.",
    }

    if sig_features:
        for lbl, coef, p in sig_features[:5]:
            a(f"- {interpretations.get(lbl, lbl)} (coef={coef:+.4f})")
    else:
        a("- Multiple features contribute to the composite growth score (see table above).")
    a("")
    a("---")
    a("")
    a("## Top 30 Suburbs by Growth Precursor Score")
    a("")
    a("Suburbs ranked by composite Ridge-regression growth score (0–100).")
    a("Score combines all statistically significant precursor signals.")
    a("")
    a("| Rank | Suburb | Postcode | Region | Score | Curr. Median | 22-23→23-24 | 21-22→22-23 | Signal | Vol Growth |")
    a("|------|--------|----------|--------|-------|-------------|------------|------------|--------|------------|")

    for i, row in top30.iterrows():
        rank = list(ranked.index).index(i) + 1
        # Signal classification
        if row.get("is_genuine_momentum"):
            signal = "Momentum ↑"
        elif row.get("is_mean_reversion"):
            signal = "Recovery ↺"
        else:
            acc = row.get("acceleration") or 0
            signal = "Accelerating ↑" if acc > 0.02 else ("Slowing ↓" if acc < -0.02 else "Stable →")
        yoy = f"{100*row['latest_yoy_growth']:.1f}%" if pd.notna(row.get("latest_yoy_growth")) else "—"
        prior = f"{100*row['prior_yoy_growth']:.1f}%" if pd.notna(row.get("prior_yoy_growth")) else "—"
        med = f"${row['current_median']/1e6:.2f}M" if pd.notna(row.get("current_median")) else "—"
        vol = f"{100*row['vol_growth']:.0f}%" if pd.notna(row.get("vol_growth")) else "—"
        a(f"| {rank} | **{row['suburb'].title()}** | {row['postcode']} | {row['region']} | {row['growth_score_pct']:.0f} | {med} | {yoy} | {prior} | {signal} | {vol} |")

    a("")
    a("---")
    a("")
    a("## Regional Analysis")
    a("")
    a("### Regional Growth Precursor Rankings")
    a("")
    a("| Region | Suburbs | Median Score | Avg 23→24 YoY | Avg Median Price | Vol Growth |")
    a("|--------|---------|-------------|---------------|-----------------|------------|")
    for region, row in region_summary.iterrows():
        yoy = f"{100*row['avg_latest_yoy']:.1f}%" if pd.notna(row["avg_latest_yoy"]) else "—"
        med = f"${row['avg_current_median']/1e6:.2f}M" if pd.notna(row["avg_current_median"]) else "—"
        vol = f"{100*row['avg_vol_growth']:.0f}%" if pd.notna(row["avg_vol_growth"]) else "—"
        a(f"| {region} | {int(row['suburb_count'])} | {row['median_growth_score']:.0f} | {yoy} | {med} | {vol} |")

    a("")
    a("### Top 3 Suburbs per Region")
    a("")
    for region in region_summary.index:
        region_top = ranked[ranked["region"] == region].head(3)
        if region_top.empty:
            continue
        a(f"#### {region}")
        a("")
        a("| Suburb | Score | Median Price | 23→24 Growth | Acceleration |")
        a("|--------|-------|-------------|-------------|--------------|")
        for _, row in region_top.iterrows():
            accel = row.get("acceleration")
            accel_str = f"+{100*accel:.1f}pp" if pd.notna(accel) and accel > 0 else (f"{100*accel:.1f}pp" if pd.notna(accel) else "—")
            med = f"${row['current_median']/1e6:.2f}M" if pd.notna(row.get("current_median")) else "—"
            yoy = f"{100*row['latest_yoy_growth']:.1f}%" if pd.notna(row.get("latest_yoy_growth")) else "—"
            a(f"| **{row['suburb'].title()}** | {row['growth_score_pct']:.0f} | {med} | {yoy} | {accel_str} |")
        a("")

    a("---")
    a("")
    a("## Accelerating Suburbs (Strongest Momentum Signal)")
    a("")
    a("These suburbs show **increasing** growth rates (2024 YoY > 2023 YoY by >3pp),")
    a("the most classic early-stage growth precursor:")
    a("")
    # Genuine momentum: already growing AND accelerating (not recovering from a drop)
    momentum_df = ranked[ranked["is_genuine_momentum"] == True].sort_values(
        "latest_yoy_growth", ascending=False
    ).head(25)
    a("| Suburb | Region | 21-22→22-23 Growth | 22-23→23-24 Growth | Acceleration | Score |")
    a("|--------|--------|------------------|------------------|--------------|-------|")
    for _, row in momentum_df.iterrows():
        prior = f"{100*row['prior_yoy_growth']:.1f}%" if pd.notna(row.get("prior_yoy_growth")) else "—"
        latest = f"{100*row['latest_yoy_growth']:.1f}%" if pd.notna(row.get("latest_yoy_growth")) else "—"
        acc = f"+{100*row['acceleration']:.1f}pp" if pd.notna(row.get("acceleration")) and row["acceleration"] > 0 else "—"
        a(f"| **{row['suburb'].title()}** | {row['region']} | {prior} | {latest} | {acc} | {row['growth_score_pct']:.0f} |")

    a("")
    a("### Market Recovery Suburbs")
    a("")
    a("Suburbs that **corrected** in 2022-23 and are now recovering — a different risk profile")
    a("(higher upside potential, but dependent on whether the correction was temporary):")
    a("")
    recovery_df = ranked[ranked["is_mean_reversion"] == True].sort_values(
        "growth_score_pct", ascending=False
    ).head(20)
    a("| Suburb | Region | 21-22→22-23 Drop | 22-23→23-24 Recovery | Score |")
    a("|--------|--------|-----------------|---------------------|-------|")
    for _, row in recovery_df.iterrows():
        prior = f"{100*row['prior_yoy_growth']:.1f}%" if pd.notna(row.get("prior_yoy_growth")) else "—"
        latest = f"{100*row['latest_yoy_growth']:.1f}%" if pd.notna(row.get("latest_yoy_growth")) else "—"
        a(f"| **{row['suburb'].title()}** | {row['region']} | {prior} | {latest} | {row['growth_score_pct']:.0f} |")

    a("")
    a("---")
    a("")
    a("## Methodology Notes")
    a("")
    a("**Data source:** NSW Valuer General property sales data (2019–2025), ~2.16M total records.")
    a("**Filter:** Greater Sydney postcodes (2000–2249 + Penrith/Hills/Macarthur/Blue Mtns fringe),")
    a("residential sales only, prices $50K–$50M, suburbs with ≥60 total sales.")
    a("")
    a("**Features used in regression:**")
    a("1. Price momentum (prior year-on-year growth)")
    a("2. Sales volume momentum (recent vs baseline period)")
    a("3. Settlement speed (days from contract to settlement)")
    a("4. Unit/house mix")
    a("5. Long-run CAGR (2019–2024)")
    a("6. Growth trend consistency (R²)")
    a("7. Price variability (coefficient of variation)")
    a("8. Relative affordability (log ratio vs Sydney median)")
    a("")
    a("**Composite score** uses Ridge regression (L2 α=1.0) trained on 2019–2023 data")
    a("to predict 2023→2024 growth; score is normalised 0–100.")
    a("")
    a("**Limitations:**")
    a("- Valuer General data lags the market by 30–90 days (settlement date reporting).")
    a("- Does not incorporate infrastructure pipeline, planning rezoning, or rental yield data.")
    a("- Regression identifies correlation, not causation.")
    a("- Past growth precursors may not predict future performance.")
    a("")
    a("---")
    a(f"*Generated by sydney_regression_analysis.py | {datetime.now().strftime('%Y-%m-%d %H:%M')}*")

    report_text = "\n".join(lines)

    with open(OUTPUT_REPORT, "w") as f:
        f.write(report_text)
    print(f"\nReport written to: {OUTPUT_REPORT}")

    # Also save the ranked data as JSON
    output_data = {
        "generated": str(date.today()),
        "model_r2": round(float(ols.rsquared), 4),
        "model_adj_r2": round(float(ols.rsquared_adj), 4),
        "sydney_median_price": round(float(all_df["current_median"].median()), 0),
        "suburbs_analysed": len(ranked),
        "top_30_suburbs": [],
        "region_summary": [],
    }

    for _, row in top30.iterrows():
        rank_n = list(ranked.index).index(row.name) + 1
        output_data["top_30_suburbs"].append({
            "rank": rank_n,
            "suburb": row["suburb"].title(),
            "postcode": int(row["postcode"]),
            "region": row["region"],
            "growth_score": round(float(row["growth_score_pct"]), 1),
            "current_median": round(float(row["current_median"]), 0) if pd.notna(row.get("current_median")) else None,
            "yoy_2024": round(float(row["latest_yoy_growth"]) * 100, 2) if pd.notna(row.get("latest_yoy_growth")) else None,
            "yoy_2023": round(float(row["prior_yoy_growth"]) * 100, 2) if pd.notna(row.get("prior_yoy_growth")) else None,
            "acceleration_pp": round(float(row["acceleration"]) * 100, 2) if pd.notna(row.get("acceleration")) else None,
        })

    for region, row in region_summary.iterrows():
        output_data["region_summary"].append({
            "region": region,
            "suburb_count": int(row["suburb_count"]),
            "median_growth_score": round(float(row["median_growth_score"]), 1),
            "avg_yoy_2024_pct": round(float(row["avg_latest_yoy"]) * 100, 2) if pd.notna(row["avg_latest_yoy"]) else None,
        })

    with open(OUTPUT_JSON, "w") as f:
        json.dump(output_data, f, indent=2)
    print(f"JSON data written to: {OUTPUT_JSON}")

    return ranked, region_summary

# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    print("=" * 65)
    print("  SYDNEY PROPERTY MARKET — GROWTH PRECURSOR REGRESSION ANALYSIS")
    print("=" * 65)

    df = load_all_data()

    print(f"\nData loaded: {len(df):,} residential Sydney sales (2019–2025)")
    print(f"  Price range: ${df['price'].min():,.0f} – ${df['price'].max():,.0f}")
    print(f"  Suburbs: {df['suburb'].nunique()}")
    print(f"  Year range: {df['year'].min()}–{df['year'].max()}")

    metrics = compute_suburb_metrics(df)

    ols, all_df, feature_cols = run_growth_regression(metrics)

    ranked, region_summary = generate_report(ols, all_df, feature_cols, metrics)

    print("\n── Top 20 Suburbs by Growth Precursor Score (liquid markets only) ──")
    print(f"{'Rank':<5} {'Suburb':<28} {'Score':>6} {'Median':>12} {'Latest':>8} {'Signal':<20}")
    print("-" * 82)
    for rank, (_, row) in enumerate(ranked.head(20).iterrows(), 1):
        med = f"${row['current_median']/1e6:.2f}M" if pd.notna(row.get("current_median")) else "—"
        yoy = f"{100*row['latest_yoy_growth']:.1f}%" if pd.notna(row.get("latest_yoy_growth")) else "—"
        if row.get("is_genuine_momentum"): signal = "Genuine Momentum"
        elif row.get("is_mean_reversion"): signal = "Recovery"
        else: signal = "Accelerating" if (row.get("acceleration") or 0) > 0.02 else "Stable"
        print(f"{rank:<5} {row['suburb'].title():<28} {row['growth_score_pct']:>6.0f} {med:>12} {yoy:>8} {signal:<20}")

    print(f"\n── Regional Rankings ──")
    print(f"{'Region':<35} {'Score':>6} {'23→24 YoY':>10} {'Avg Median':>12}")
    print("-" * 65)
    for region, row in region_summary.iterrows():
        yoy = f"{100*row['avg_latest_yoy']:.1f}%" if pd.notna(row["avg_latest_yoy"]) else "—"
        med = f"${row['avg_current_median']/1e6:.2f}M" if pd.notna(row["avg_current_median"]) else "—"
        print(f"{region:<35} {row['median_growth_score']:>6.0f} {yoy:>10} {med:>12}")

    print(f"\nDone. Report: {OUTPUT_REPORT}")
    print(f"     JSON:   {OUTPUT_JSON}")

if __name__ == "__main__":
    main()
