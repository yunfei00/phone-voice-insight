"""Isolated Celery entry point; refuses to run outside the dedicated fixture database."""

from __future__ import annotations

import os

import django
import httpx
from collectors.honor_club.client import HonorClubClient
from collectors.honor_club.collector import HonorClubCollector

from config.celery import app


def main() -> None:
    if os.environ.get("POSTGRES_DB") != "pvi_honor_worker_fixture":
        raise RuntimeError("Dedicated fixture database required")
    django.setup()
    from apps.collection.services import collection_runner

    def fixture_collector(source_code: str, /) -> HonorClubCollector:
        if source_code != "HONOR_CLUB":
            raise AssertionError("Unexpected fixture source")
        def request(req: httpx.Request) -> httpx.Response:
            if req.url.host != "club.honor.com":
                raise AssertionError("Unexpected fixture URL")
            with httpx.Client(trust_env=False, timeout=25) as local:
                result = local.get(f"http://fixture:8090{req.url.raw_path.decode('ascii')}")
            return httpx.Response(result.status_code, headers=result.headers, content=result.content)

        return HonorClubCollector(HonorClubClient(transport=httpx.MockTransport(request)))

    setattr(collection_runner, "get_collector", fixture_collector)
    app.worker_main(["worker", "--pool=solo", "--loglevel=INFO", "--without-gossip", "--without-mingle"])


if __name__ == "__main__":
    main()
