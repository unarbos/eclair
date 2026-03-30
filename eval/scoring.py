"""
Scoring logic for Eclair SN66.

Winner-take-all with epsilon beat threshold.
King-of-the-hill: new miner must beat current king's win rate by EPSILON to dethrone.
"""
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("eclair.scoring")

DEFAULT_MIN_SAMPLES = 5
DEFAULT_EPSILON = 0.05


def compute_winner_weights(
    scores: Dict[str, Dict],
    dq_reasons: Dict[str, str],
    miners: Dict[str, Dict],
    n_uids: int,
    hotkey_to_uid: Dict[str, int],
    min_samples: int = DEFAULT_MIN_SAMPLES,
    epsilon: float = DEFAULT_EPSILON,
) -> Tuple[List[int], List[float], Optional[str]]:
    """
    Winner-take-all weight computation.

    1. Filter: only miners with ≥ min_samples and not disqualified
    2. Sort by commit block (earliest first)
    3. King-of-the-hill: earliest miner is default king; later miners must
       beat king's win_rate by epsilon to dethrone
    4. Return uids, weights (king=1.0, rest=0.0), king_hotkey

    Returns (uids, weights, king_hotkey). king_hotkey is None if no eligible miners.
    """
    candidates = []
    for hotkey, score_data in scores.items():
        if hotkey in dq_reasons:
            continue
        if hotkey not in miners:
            continue
        if hotkey not in hotkey_to_uid:
            continue
        total = score_data.get("total", 0)
        if total < min_samples:
            continue
        win_rate = score_data.get("win_rate", 0.0)
        commit_block = miners[hotkey].get("block", float("inf"))
        candidates.append((hotkey, win_rate, commit_block))

    if not candidates:
        return [], [], None

    # Sort by commit block (earliest first)
    candidates.sort(key=lambda x: x[2])

    # King-of-the-hill
    king_hotkey = candidates[0][0]
    king_wr = candidates[0][1]

    for hotkey, wr, _ in candidates[1:]:
        if wr > king_wr + epsilon:
            king_hotkey = hotkey
            king_wr = wr

    # Build weight vector
    uids = []
    weights = []
    for hotkey in miners:
        if hotkey in hotkey_to_uid:
            uid = hotkey_to_uid[hotkey]
            uids.append(uid)
            weights.append(1.0 if hotkey == king_hotkey else 0.0)

    return uids, weights, king_hotkey


def compute_win_rate(wins: int, total: int) -> float:
    """Compute win rate with Laplace smoothing for small samples."""
    if total == 0:
        return 0.0
    # Simple ratio for now; could add Bayesian smoothing later
    return wins / total
