"""
Re-exports IBroker for convenience.
Concrete implementations:
  paper_broker.PaperBroker   — full simulation, no network
  live_broker.LivePolymarketBroker — production (TODO)
"""

from mm.core.interfaces import IBroker

__all__ = ["IBroker"]
