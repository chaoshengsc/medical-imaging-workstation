"""Check the original reported 00012 acquisitions through the fixed product candidate."""

import json
import sys
from pathlib import Path

from run_disclosed import install


def main(candidate):
    install(candidate)
    archive = Path("experiments/results/renal_mass_fat_refine_20261128/renal_dev")
    sys.path.insert(0, str(archive))
    import run_public_00012

    prior = json.loads((archive / "original_seed_metrics.json").read_text())
    branch = Path(
        "experiments/.seg3d_cache/renal_mass_fat_refine_20261128/renal_signed/workstation_ui/renal_terminal_branch.py"
    )
    assert run_public_00012.main(branch) == prior
    print("All three native source seeds retain the previous 00012 measurements.")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
