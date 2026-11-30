"""Operator limits set wide open, for tests that check something else. The real bot won't start
without all six limits, so any test that runs a cycle has to set them."""
import config

OPEN = dict(MAX_POSITION_PCT=100.0, MAX_EXPOSURE_PCT=100.0, DAILY_LOSS_LIMIT=1e9, MAX_DRAWDOWN_PCT=100.0,
            DATA_AGE_LIMIT=1e9, TRADING_HOURS="00:00-24:00")


class open_limits:
    """`with open_limits(DATA_AGE_LIMIT=5):` sets every operator limit (open unless given)."""
    def __init__(self, **kw):
        self.kw, self.old = dict(OPEN, **kw), {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(config, k)
            setattr(config, k, v)
        return self

    def __exit__(self, *a):
        for k, v in self.old.items():
            setattr(config, k, v)
