"""Query metriche: lavoro limitato e timeout isolati, senza transazioni condivise."""
import asyncio
import logging

import asyncpg

logger = logging.getLogger(__name__)

# idx_prices_scraped_at (infra/init.sql): il LIMIT precede filtri e aggregazioni,
# così anche un giorno con molti scrape non allarga il campione senza limite.
PRICE_WINDOW_DAYS = 7
PRICE_ROW_LIMIT = 50_000
RECENT_PRICES_CTE = f"""
    WITH recent_prices AS MATERIALIZED (
        SELECT product_id, store_id, price, is_current, scraped_at
        FROM prices
        WHERE scraped_at >= now() - interval '{PRICE_WINDOW_DAYS} days'
        ORDER BY scraped_at DESC
        LIMIT {PRICE_ROW_LIMIT}
    )
"""


async def optional_metric(name, fetch, query, *args):
    """Un timeout significa dato sconosciuto, non zero; gli altri errori emergono."""
    try:
        return await fetch(query, *args, timeout=15)
    except (asyncpg.exceptions.QueryCanceledError, asyncio.TimeoutError):
        logger.warning("Metric %s timed out; recording null and continuing", name)
        return None
