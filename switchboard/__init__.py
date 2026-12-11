"""Switchboard — capability-aware routing with live failover.

Design gate: nothing here routes traffic until the provider pool is measured
(see PLAN.md M0). The package stays importable so tests can grow first.
"""

__version__ = "0.1.0"
