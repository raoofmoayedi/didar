import json

from django.core.management.base import BaseCommand

from catalog.models import Source


class Command(BaseCommand):
    help = (
        "Report configured crawl scope and last persisted coverage; never performs network calls."
    )

    def handle(self, *args, **options):
        sources = []
        for source in Source.objects.select_related("store").order_by("key"):
            last = source.runs.order_by("-started_at", "-pk").first()
            config = source.config if isinstance(source.config, dict) else {}
            sources.append(
                {
                    "source": source.key,
                    "enabled": source.enabled and source.store.is_active,
                    "is_demo": source.store.is_demo,
                    "adapter": source.adapter,
                    "configured_records": len(config.get("records", []))
                    if isinstance(config.get("records", []), list)
                    else None,
                    "configured_urls": len(config.get("urls", []))
                    if isinstance(config.get("urls", []), list)
                    else None,
                    "discovery_configured": isinstance(config.get("discovery"), dict),
                    "last_run": None
                    if last is None
                    else {
                        "id": last.pk,
                        "status": last.status,
                        "processed": last.processed,
                        "failed": last.failed,
                        "finished_at": last.finished_at.isoformat() if last.finished_at else None,
                        "coverage": last.coverage,
                    },
                }
            )
        self.stdout.write(
            json.dumps(
                {
                    "sources": sources,
                    "active_live_sources": sum(
                        item["enabled"] and not item["is_demo"] and item["adapter"] == "jsonld"
                        for item in sources
                    ),
                    "entire_store_catalog_verified": False,
                },
                ensure_ascii=False,
            )
        )
