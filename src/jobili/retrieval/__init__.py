"""HTTP-first retrieval: strategy selection, route-affine session protocols and fallback budgets.

Kept import-light on purpose (no engine imports): providers, transports and the browser layer all
depend on it. See ``strategy.py`` for the API -> HTTP -> BrowserOxide order and ``plan.py`` for the
startup rollout controls.
"""
