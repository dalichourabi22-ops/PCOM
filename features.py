import numpy as np
import pandas as pd

TARGET_COLUMNS = [
    "target_ghsa_low_count_90d",
    "target_ghsa_moderate_count_90d",
    "target_ghsa_high_count_90d",
    "target_ghsa_critical_count_90d",
    "target_ghsa_unknown_count_90d",
]

NON_FEATURE_COLUMNS = ["purl", "package_created_at", "published_at"] + TARGET_COLUMNS

SEVERITIES = ["low", "moderate", "high", "critical"]  # "unknown" ist in den Daten immer 0


def _cols(data: pd.DataFrame, template: str, months) -> list:
    """Spaltennamen wie 'ghsa_low_count_M{i}' für die angegebenen Monate, soweit vorhanden."""
    names = [template.format(i=i) for i in months]
    return [c for c in names if c in data.columns]


def _num(data: pd.DataFrame, cols: list) -> pd.DataFrame:
    if not cols:
        return pd.DataFrame(index=data.index)
    return data[cols].apply(pd.to_numeric, errors="coerce")


def engineer_features(df: pd.DataFrame) -> pd.DataFrame:
    """
    Wandelt die Rohspalten in Modell-Features um. Die ursprünglichen Features
    (package_age_days, Momentum-Verhältnisse, total_historical_ghsa,
    recent_vulnerability_count_3m) bleiben erhalten. Neu sind Summen, Trends und
    Aktivitätsmaße pro Schweregrad sowie Issue-/PR-Kennzahlen.
    """
    data = df.copy()
    new = {}

    # 1. Paketalter zum Release-Zeitpunkt (Tage)
    created = pd.to_datetime(data["package_created_at"], errors="coerce", utc=True)
    published = pd.to_datetime(data["published_at"], errors="coerce", utc=True)
    new["package_age_days"] = (published - created).dt.total_seconds() / 86400.0

    # 2. Download-Momentum (letzte 3 Monate vs. 12-Monats-Schnitt)
    dl_all = _num(data, _cols(data, "package_downloads_M{i}", range(12)))
    dl_recent = _num(data, _cols(data, "package_downloads_M{i}", range(3)))
    if not dl_all.empty and not dl_recent.empty:
        m3, m12 = dl_recent.mean(axis=1), dl_all.mean(axis=1)
        new["downloads_3m_avg"] = m3
        new["downloads_12m_avg"] = m12
        new["download_momentum"] = m3 / (m12 + 1e-9)
        new["log_downloads_12m_avg"] = np.log1p(m12)

    # 3. Release-Momentum
    rel_all = _num(data, _cols(data, "package_stable_release_count_M{i}", range(12)))
    rel_recent = _num(data, _cols(data, "package_stable_release_count_M{i}", range(3)))
    if not rel_all.empty and not rel_recent.empty:
        r3, r12 = rel_recent.mean(axis=1), rel_all.mean(axis=1)
        new["releases_3m_avg"] = r3
        new["releases_12m_avg"] = r12
        new["release_momentum"] = r3 / (r12 + 1e-9)

    # 4. Schwachstellen-Historie (ursprüngliche Features)
    hist_total_cols = [
        c for c in ["ghsa_low_count", "ghsa_moderate_count", "ghsa_high_count",
                    "ghsa_critical_count", "ghsa_unknown_count"]
        if c in data.columns
    ]
    if hist_total_cols:
        new["total_historical_ghsa"] = _num(data, hist_total_cols).sum(axis=1)

    ghsa_recent_cols = [
        c for c in data.columns
        if c.startswith("ghsa_") and not c.startswith("target_")
        and any(c.endswith(f"_M{i}") for i in range(3))
    ]
    if ghsa_recent_cols:
        new["recent_vulnerability_count_3m"] = _num(data, ghsa_recent_cols).sum(axis=1)

    # 5. NEU: Historie pro Schweregrad (Summen, Trend, Aktivität, Zeit seit letztem Advisory)
    sum3_all = sum6_all = sum12_all = 0
    sum12 = {}
    for s in SEVERITIES:
        tpl = f"ghsa_{s}_count_M{{i}}"
        m12_df = _num(data, _cols(data, tpl, range(12)))
        if m12_df.empty:
            continue
        m3_df = _num(data, _cols(data, tpl, range(3)))
        m6_df = _num(data, _cols(data, tpl, range(6)))
        older_df = _num(data, _cols(data, tpl, range(3, 12)))

        s3, s6, s12 = m3_df.sum(axis=1), m6_df.sum(axis=1), m12_df.sum(axis=1)
        new[f"ghsa_{s}_sum_3m"] = s3
        new[f"ghsa_{s}_sum_6m"] = s6
        new[f"ghsa_{s}_sum_12m"] = s12
        new[f"ghsa_{s}_trend"] = m3_df.mean(axis=1) - older_df.mean(axis=1)

        active = (m12_df.fillna(0).values > 0)
        new[f"ghsa_{s}_months_active"] = active.sum(axis=1)
        new[f"ghsa_{s}_months_since_last"] = np.where(active.any(axis=1), active.argmax(axis=1), 12)

        total_col = f"ghsa_{s}_count"
        if total_col in data.columns:
            new[f"ghsa_{s}_older_history"] = (
                pd.to_numeric(data[total_col], errors="coerce") - s12
            ).clip(lower=0)

        sum3_all, sum6_all, sum12_all = sum3_all + s3, sum6_all + s6, sum12_all + s12
        sum12[s] = s12

    if sum12:
        new["ghsa_all_sum_3m"] = sum3_all
        new["ghsa_all_sum_6m"] = sum6_all
        new["ghsa_all_sum_12m"] = sum12_all
        if "high" in sum12 and "critical" in sum12:
            new["ghsa_high_crit_share_12m"] = (sum12["high"] + sum12["critical"]) / (sum12_all + 1.0)

    # 6. NEU: Issue-/PR-Aktivität über 12 Monate
    def _sum12(template):
        cols = _cols(data, template, range(12))
        return _num(data, cols).sum(axis=1, min_count=1) if cols else None

    issues_opened = _sum12("issues_opened_M{i}")
    issues_closed = _sum12("issues_closed_M{i}")
    prs_opened = _sum12("pull_requests_opened_M{i}")
    prs_merged = _sum12("pull_requests_merged_M{i}")
    if issues_opened is not None:
        new["issues_opened_12m"] = issues_opened
    if issues_closed is not None:
        new["issues_closed_12m"] = issues_closed
    if issues_opened is not None and issues_closed is not None:
        new["issue_close_ratio"] = issues_closed / (issues_opened + 1.0)
    if prs_opened is not None:
        new["prs_opened_12m"] = prs_opened
    if prs_merged is not None:
        new["prs_merged_12m"] = prs_merged
    if prs_opened is not None and prs_merged is not None:
        new["pr_merge_ratio"] = prs_merged / (prs_opened + 1.0)
    if "issues_open_at_month_end_M0" in data.columns:
        new["issues_open_now"] = pd.to_numeric(data["issues_open_at_month_end_M0"], errors="coerce")

    # Kennungen, Rohzeitstempel und Targets entfernen
    feature_cols = [c for c in data.columns if c not in NON_FEATURE_COLUMNS]
    base = data[feature_cols].apply(pd.to_numeric, errors="coerce")
    extra = pd.DataFrame(new, index=data.index)
    extra = extra[[c for c in extra.columns if c not in base.columns]]
    return pd.concat([base, extra], axis=1)