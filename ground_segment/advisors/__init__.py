"""Advisory planning agents: Navigator, Economist and Scout.

These modules are pure calculators. They read catalog, market and stream data and
return proposals. They never submit actions, never call metered endpoints and are not
wired into the fast loop, so the single-writer rule is untouched.
"""
