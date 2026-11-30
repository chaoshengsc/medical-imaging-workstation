"""Run the previous native-grid scorer on the 25 previously disclosed KiTS23 cases."""

import sys
from pathlib import Path

PREVIOUS = Path(__file__).resolve().parents[1] / "real_reference_poles_deep_20261128"
sys.path.insert(0, str(PREVIOUS))
import score_known_kidneys as scorer

previous_paths = scorer.paths


def known_paths(number, case):
    if 22 <= number <= 24:
        cohort = scorer.REPEAT / "repaired_holdout_00022_00024"
        return cohort, cohort / "model_cache" / (case + ".npz")
    return previous_paths(number, case)


if __name__ == "__main__":
    scorer.paths = known_paths
    scorer.main()
