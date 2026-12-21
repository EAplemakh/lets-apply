"""An isolated end-to-end run with no Telegram or private configuration."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .database import open_database
from .demo import changed_rate, publications
from .matching import format_money
from .models import Outcome
from .presentation import draft
from .profile import EXAMPLE, load_profile
from .store import Store


async def run(path: Path) -> None:
    profile = load_profile(EXAMPLE)
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    batch = publications("ready", now) + publications("role", now)
    async with open_database(path) as sessions:
        store = Store(sessions, 1, profile)
        items = await store.ingest(batch, now)
        print(f"Вымышленные источники A и B · публикаций {len(batch)} · заказов {len(items)}")
        for outcome in (Outcome.FIT, Outcome.CHECK):
            group = [i.snapshot for i in items if i.snapshot.result.outcome == outcome]
            print(f"\n{outcome} · {len(group)}")
            for entry in group:
                print(f"{entry.result.score}/100 · {entry.job.company} · {entry.job.title}")
                if entry.job.budget:
                    print(format_money(entry.job.budget))
                for reason in entry.result.reasons:
                    print(reason)
                for source, url in entry.links:
                    print(f"Источник {source} · {url}")
        ready = items[0]
        print("\nЧерновик · ничего не отправлено")
        print(draft(ready.snapshot.job, ready.snapshot.result, profile))
        await store.mark(ready, "saved")

    async with open_database(path) as sessions:
        store = Store(sessions, 1, profile)
        later = now + timedelta(hours=1)
        repeated = await store.ingest(batch, later)
        await store.ingest([changed_rate(now, later)], later)
        saved = await store.saved(later)
        entry = saved[0].snapshot
        print(f"\nПосле перезапуска и повторного сбора · заказов {len(repeated)}")
        print(f"Закладок {len(saved)} · ссылок {len(entry.links)}")
        if entry.job.budget:
            print(f"Новая ставка · {format_money(entry.job.budget)}")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory) / "demo.sqlite"))
