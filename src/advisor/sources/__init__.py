"""Clients for outside data sources."""

import logging

# httpx logs every request URL at INFO. Some APIs (SolarEdge, ENTSO-E) take their key in the
# query string, so keep those lines out of the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
