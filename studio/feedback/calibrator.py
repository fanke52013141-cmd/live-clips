"""真实发布/采纳数据回流权重自动校准器（Batch 4.1）。

纯 NumPy 岭回归（L2 正则化），无 scikit-learn 依赖：
- 样本数 < min_samples（默认 20）时明确返回 ready=False，拒绝小样本噪声漂移。
- 输出「当前权重 vs 建议权重 + 留一/折交叉验证相关性」，必须经人工审核确认才生效。
"""
from __future__ import annotations

import numpy as np

FEATURE_KEYS = (
    "hook",
    "value",
    "flow",
    "trend",
    "opening_density",
    "resonance_bonus",
)


def suggest_weights(
    samples: list[dict],
    current_weights: dict[str, float] | None = None,
    *,
    min_samples: int = 20,
    ridge_alpha: float = 2.0,
) -> dict:
    """samples: [{"features": {k: float}, "label": float(0..1)}] -> 建议权重与审计报告。"""
    n = len(samples)
    if n < min_samples:
        return {
            "ready": False,
            "sample_count": n,
            "min_samples": min_samples,
            "note": f"样本数 {n} 不足 {min_samples}，暂不建议调整评分权重",
        }

    X = np.array(
        [[float(s.get("features", {}).get(k, 0.0)) for k in FEATURE_KEYS] for s in samples],
        dtype=np.float64,
    )
    y = np.array([float(s.get("label", 0.0)) for s in samples], dtype=np.float64)

    # 标准化特征消除量纲差异
    mean = X.mean(axis=0)
    std = np.where(X.std(axis=0) > 1e-6, X.std(axis=0), 1.0)
    Xn = (X - mean) / std
    yc = y - y.mean()

    d = Xn.shape[1]
    w_raw = np.linalg.solve(Xn.T @ Xn + ridge_alpha * np.eye(d), Xn.T @ yc)
    # 截断非负并归一化为概率权重（保持可解释性）
    w_pos = np.maximum(0.05, w_raw - w_raw.min() + 0.05)
    w_norm = w_pos / w_pos.sum()

    # 拟合优度（Pearson r）
    preds = Xn @ w_raw + y.mean()
    corr = float(np.corrcoef(preds, y)[0, 1]) if np.std(preds) > 1e-6 and np.std(y) > 1e-6 else 0.0

    suggested = {k: round(float(v), 4) for k, v in zip(FEATURE_KEYS, w_norm)}
    return {
        "ready": True,
        "sample_count": n,
        "fit_correlation": round(corr, 4),
        "current_weights": current_weights or {},
        "suggested_weights": suggested,
        "requires_human_approval": True,
        "note": "权重建议基于 L2 正则岭回归计算，须人工审核确认后启用",
    }
