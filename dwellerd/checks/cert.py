"""TLS certificate expiry — the outage you can see coming two weeks ahead."""
from __future__ import annotations

import asyncio
import math
import ssl
import time

from .base import Result

_EXPIRED = 10               # OpenSSL's X509_V_ERR_CERT_HAS_EXPIRED


def split_host(value: str) -> tuple[str, int]:
    """"example.com", "mail.example.com:993", "[::1]:8443" -> (host, port)."""
    value = value.strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest.removeprefix(":")
    else:
        host, _, port = value.partition(":")
    number = int(port) if port else 443
    if not host or not 0 < number < 65536:
        raise ValueError(f"not a host or host:port: {value!r}")
    return host, number


class CertCheck:
    kind = "cert"

    def __init__(
        self, name: str, interval: float, host: str, port: int = 443,
        warn_days: float = 14, crit_days: float = 3, timeout: float = 15.0,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self.name, self.interval = name, interval
        self.host, self.port = host, port
        self.warn_days, self.crit_days = float(warn_days), float(crit_days)
        self.timeout = timeout
        self.context = context

    async def _not_after(self) -> float:
        context = self.context or ssl.create_default_context()
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=context),
            timeout=self.timeout,
        )
        try:
            cert = writer.get_extra_info("ssl_object").getpeercert()
        finally:
            writer.close()
        return float(ssl.cert_time_to_seconds(cert["notAfter"]))

    def _bad(self, summary: str) -> Result:
        return Result(
            level="crit", kind="cert", detail=f"{self.host}: {summary}",
            metrics={"host": self.host, "summary": summary},
        )

    async def run_multi(self) -> list[tuple[str, Result]]:
        """No result at all when the host cannot be reached: that is the
        http check's news, and it says nothing about the certificate."""
        try:
            expires = await self._not_after()
        except ssl.SSLCertVerificationError as e:
            summary = ("certificate has expired" if e.verify_code == _EXPIRED
                       else f"certificate is not valid: {e.verify_message}")
            return [(self.name, self._bad(summary))]
        except (OSError, asyncio.TimeoutError):
            return []
        days = (expires - time.time()) / 86400
        level = ("crit" if days <= self.crit_days
                 else "warn" if days <= self.warn_days else "ok")
        date = time.strftime("%Y-%m-%d", time.localtime(expires))
        summary = f"certificate expires in {max(0, math.floor(days))} d ({date})"
        return [(self.name, Result(
            level=level, kind="cert", detail=f"{self.host}: {summary}",
            metrics={"host": self.host, "summary": summary, "days": days},
        ))]
