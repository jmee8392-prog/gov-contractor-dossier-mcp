"""Actor entry point for Federal Contractor Diligence Dossier MCP server."""

from __future__ import annotations

import asyncio
import os

import uvicorn
from apify import Actor

from src.server import create_app, execute_dossiers


async def main() -> None:
    async with Actor:
        if os.getenv("APIFY_META_ORIGIN") == "STANDBY":
            port = int(os.getenv("ACTOR_WEB_SERVER_PORT", "8080"))
            config = uvicorn.Config(
                create_app(),
                host="0.0.0.0",
                port=port,
                log_level="info",
            )
            server = uvicorn.Server(config)
            await server.serve()
            return

        actor_input = await Actor.get_input() or {}
        companies = actor_input.get("companies") or ["Lockheed Martin"]
        lookback_days = actor_input.get("lookbackDays", 365)
        max_awards = actor_input.get("maxAwardsPerCompany", 10)
        include_grants = bool(actor_input.get("includeGrants", False))
        sam_api_key = actor_input.get("samApiKey")
        result = await execute_dossiers(
            companies,
            lookback_days=lookback_days,
            max_awards=max_awards,
            include_grants=include_grants,
            sam_api_key=sam_api_key,
        )
        items = result.get("items", []) if isinstance(result, dict) else result
        await Actor.push_data(items)


if __name__ == "__main__":
    asyncio.run(main())
