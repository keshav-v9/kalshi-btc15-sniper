"""Spot venue adapters for BRTI constituent exchanges.

Constituents verified only partially (Nov 2026): Coinbase, Kraken, Bitstamp,
Gemini, Bullish (added Dec 2024), Crypto.com (added Mar 2025) and LMAX Digital.
itBit/Paxos was suspended from BRTI effective Jul 27 2026. LMAX Digital has no
public unauthenticated market-data websocket, so it is not included; confirm the
current roster against CF Benchmarks' constituent-exchange list.
"""

from sniper.feeds.spot.base import SpotAdapter, TopOfBook
from sniper.feeds.spot.bitstamp import Bitstamp
from sniper.feeds.spot.bullish import Bullish
from sniper.feeds.spot.coinbase import Coinbase
from sniper.feeds.spot.cryptocom import CryptoCom
from sniper.feeds.spot.gemini import Gemini
from sniper.feeds.spot.kraken import Kraken

ADAPTERS: dict[str, type[SpotAdapter]] = {
    "coinbase": Coinbase,
    "kraken": Kraken,
    "bitstamp": Bitstamp,
    "gemini": Gemini,
    "bullish": Bullish,
    "cryptocom": CryptoCom,
}

__all__ = ["ADAPTERS", "SpotAdapter", "TopOfBook"]
