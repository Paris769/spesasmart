"""
Agente ANALYST — scrive KPI in state/metrics.json (sola lettura sul DB).

Il conteggio prezzi correnti è una stima di catalogo. Copertura e riepiloghi
catene riguardano un campione recente limitato; i timeout producono null.
"""
import asyncio
import datetime

from agents.common.db import connect
from agents.common.metrics import (
    optional_metric, PRICE_ROW_LIMIT, PRICE_WINDOW_DAYS, RECENT_PRICES_CTE,
)
from agents.common.state import write_state


async def main() -> None:
    conn = await connect()
    try:
        total = await optional_metric(
            "products_total", conn.fetchval, "SELECT count(*) FROM products"
        )
        with_img = await optional_metric(
            "products_with_image", conn.fetchval,
            "SELECT count(*) FROM products WHERE image_url IS NOT NULL AND image_url<>''"
        )
        # reltuples dell'indice PARZIALE conta solo is_current=TRUE, senza leggere
        # prices. Non usare reltuples della tabella: includerebbe lo storico.
        # Supporta anche il vecchio nome, senza sommare i due indici duplicati.
        prices_cur = await optional_metric(
            "prices_current", conn.fetchval,
            """
            SELECT round(c.reltuples)::bigint
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE c.oid IN (
                to_regclass('public.idx_prices_current_product_store'),
                to_regclass('public.idx_prices_product_store')
            )
              AND i.indrelid = 'public.prices'::regclass
              AND i.indisvalid AND i.indisready AND c.reltuples >= 0
              AND pg_get_expr(i.indpred, i.indrelid) = '(is_current = true)'
            ORDER BY (c.relname = 'idx_prices_current_product_store') DESC
            LIMIT 1
            """
        )
        cov = await optional_metric(
            "coverage_multi_pct", conn.fetchrow,
            RECENT_PRICES_CTE + """
            , pp AS (
                SELECT product_id, count(DISTINCT store_id) AS n
                FROM recent_prices WHERE is_current = TRUE GROUP BY product_id
            )
            SELECT count(*) AS tot, count(*) FILTER (WHERE n >= 2) AS multi FROM pp
            """
        )
        chains = await optional_metric(
            "chains", conn.fetch,
            RECENT_PRICES_CTE + """
            SELECT c.slug, c.has_online_shop,
                   CASE
                       WHEN count(p.store_id) FILTER (WHERE p.is_current) > 0
                           THEN count(p.store_id) FILTER (WHERE p.is_current)
                       WHEN EXISTS (
                           SELECT 1 FROM stores s2
                           JOIN LATERAL (
                               SELECT 1 FROM prices p2
                               WHERE p2.store_id = s2.id AND p2.is_current = TRUE
                               LIMIT 1
                           ) present ON TRUE
                           WHERE s2.chain_id = c.id
                       ) THEN NULL
                       ELSE 0
                   END AS prezzi,
                   round(EXTRACT(EPOCH FROM (now() - max(p.scraped_at)))/3600, 1) AS eta_ore
            FROM chains c
            LEFT JOIN stores s ON s.chain_id = c.id
            LEFT JOIN recent_prices p ON p.store_id = s.id
            GROUP BY c.id, c.slug, c.has_online_shop
            ORDER BY prezzi DESC NULLS LAST
            """
        )
        # Il probe EXISTS usa idx_prices_store_current, fermandosi alla prima
        # riga per negozio. Zero è certo; fuori campione con prezzi resta null.
        zero = await optional_metric(
            "zero_result_searches", conn.fetch,
            """
            SELECT lower(query) AS q, count(*) AS n
            FROM search_log
            WHERE n_results = 0 AND created_at > now() - interval '30 days'
            GROUP BY lower(query) ORDER BY n DESC LIMIT 25
            """
        )
        top = await optional_metric(
            "top_searches", conn.fetch,
            """
            SELECT lower(query) AS q, count(*) AS n
            FROM search_log
            WHERE created_at > now() - interval '30 days'
            GROUP BY lower(query) ORDER BY n DESC LIMIT 25
            """
        )

        metrics = {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "products_total": total,
            "products_with_image": with_img,
            "image_pct": (
                None if total is None or with_img is None
                else round(100 * with_img / total, 1) if total else 0
            ),
            "prices_current": prices_cur,
            "coverage_multi_pct": (
                round(100 * cov["multi"] / cov["tot"], 1)
                if cov is not None and cov["tot"] else None
            ),
            "chains": [
                {
                    "slug": r["slug"],
                    "has_online_shop": bool(r["has_online_shop"]),
                    "prezzi": int(r["prezzi"]) if r["prezzi"] is not None else None,
                    "eta_ore": float(r["eta_ore"]) if r["eta_ore"] is not None else None,
                }
                for r in chains
            ] if chains is not None else None,
            "zero_result_searches": [
                {"q": r["q"], "n": int(r["n"])} for r in zero
            ] if zero is not None else None,
            "top_searches": [
                {"q": r["q"], "n": int(r["n"])} for r in top
            ] if top is not None else None,
            "price_metrics": {
                "prices_current_method": "partial_index_reltuples_estimate",
                "coverage_and_chain_counts_method": "recent_price_sample",
                "window_days": PRICE_WINDOW_DAYS,
                "row_limit": PRICE_ROW_LIMIT,
            },
        }
        write_state("metrics.json", metrics)
        print(
            f"analyst: {total} prodotti, foto {metrics['image_pct']}%, "
            f"copertura 2+ negozi {metrics['coverage_multi_pct']}%, "
            f"{len(zero) if zero is not None else 'n/d'} query a zero risultati"
        )
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
