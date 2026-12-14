"""Write examples/sample_meter.csv: 10 weeks of synthetic 15-min load and PV for a Vendée workshop.

    python examples/make_sample_data.py
"""

from datetime import date
from pathlib import Path

from advisor import sample

out = Path(__file__).parent / "sample_meter.csv"
sample.write_csv(sample.synthetic_history(date(2026, 9, 1), 70, seed=0), str(out))
print(f"wrote {out}")
