"""Live NSE client with stronger session warm-up and cookie handling."""
from __future__ import annotations
import time
import requests
from src.utils.logger import get_logger

logger = get_logger("nse_client")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "X-Requested-With": "XMLHttpRequest",
}


class NSEClient:
    BASE = "https://www.nseindia.com"

    def __init__(self, proxies=None):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        if proxies:
            self.session.proxies.update(proxies)
        self._warm_up()

    def _warm_up(self):
        try:
            # Build cookies by visiting real pages first.
            self.session.get(self.BASE, timeout=15,
                             headers={"Referer": "https://www.google.com/"})
            time.sleep(1.5)
            self.session.get(f"{self.BASE}/option-chain", timeout=15,
                             headers={"Referer": self.BASE})
            time.sleep(1.5)
            logger.info("Warm-up OK; %d cookies.", len(self.session.cookies))
        except requests.RequestException as e:
            logger.warning("Warm-up failed: %s", e)

    def _get(self, path, referer=None, retries=4):
        url = f"{self.BASE}{path}"
        headers = {"Referer": referer or f"{self.BASE}/option-chain"}
        for i in range(retries):
            try:
                r = self.session.get(url, headers=headers, timeout=20)
                if r.status_code == 200 and r.text.strip():
                    return r.json()
                logger.warning("Status %s len=%d (try %d)",
                               r.status_code, len(r.text), i + 1)
            except requests.RequestException as e:
                logger.warning("Error: %s (try %d)", e, i + 1)
            time.sleep(3 * (i + 1))
            self._warm_up()
        raise RuntimeError(f"Failed to fetch {path} after {retries} tries")

    def option_chain(self, symbol="NIFTY"):
        return self._get(f"/api/option-chain-indices?symbol={symbol}",
                         referer=f"{self.BASE}/option-chain")

    def fii_dii(self):
        return self._get("/api/fiidiiTradeReact",
                         referer=f"{self.BASE}/reports")

    def all_indices(self):
        return self._get("/api/allIndices", referer=self.BASE)
