"""Weekly live vs backtest report. Thin wrapper; see ``backtest/live_report.py``.

uv run python research/live_vs_backtest.py --from 2027-01-04 --to 2027-01-08 --spec <json>
"""

import sys

from backtest.live_report import main

if __name__ == "__main__":
    main(sys.argv[1:])
