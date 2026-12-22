import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from lets_apply.collection import summarize
from lets_apply.database import open_database
from lets_apply.demo import publications
from lets_apply.profile import EXAMPLE, load_profile
from lets_apply.search import deliver_one
from lets_apply.store import JOB, SNAPSHOT, Store


def seed_0005(path, profile, now):
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        config = Config()
        config.set_main_option("script_location", str(Path("lets_apply/migrations").resolve()))
        config.attributes["connection"] = conn
        command.upgrade(config, "0005")
        for i, name in enumerate(("ru", "role", "similar"), 1):
            (post,) = publications(name, now)
            snapshot = summarize([post], now, profile, now)
            conn.exec_driver_sql(
                "INSERT INTO orders VALUES (?,101,'saved',1,?)",
                (i, SNAPSHOT.dump_json(snapshot).decode()),
            )
            conn.exec_driver_sql(
                """INSERT INTO publications
                (owner_id,source,external_id,order_id,url_key,company_key,role_key,first_seen,payload)
                VALUES (101,'Test',?,?,'url','company','role',?,?)""",
                (name, i, now.isoformat(), JOB.dump_json(post.job).decode()),
            )
        conn.exec_driver_sql("INSERT INTO paused VALUES (101)")
        conn.exec_driver_sql("INSERT INTO outbox VALUES (101,1,'pending',1,NULL)")
        conn.exec_driver_sql("INSERT INTO outbox VALUES (101,2,'sending',1,42)")
        conn.exec_driver_sql(
            """INSERT INTO sources
            (owner_id,source,attempt,due,failures,pages,received,duplicates,digest)
            VALUES (101,'Test',1,1,0,1,3,0,?)""",
            (json.dumps({"orders": [3], "due": 2}),),
        )
        conn.exec_driver_sql(
            """INSERT INTO application_events VALUES
            (1,101,1,0,1,'APPLY','{"stage":"Откликнулся"}')"""
        )
        conn.exec_driver_sql("INSERT INTO application_forms VALUES (101,1,1,'NOTE',7,NULL)")
    engine.dispose()


async def test_migrate_populated_queue_and_form(tmp_path):
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    profile = load_profile(EXAMPLE)
    path = tmp_path / "migrate.sqlite"
    seed_0005(path, profile, now)
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 123
    async with open_database(path) as db:
        store = Store(db, 101, profile)
        await store.recover()
        assert (await store.form()).prompt_id == 7
        assert (await store.history(1))[0].deal.step is None
        assert len(await store.saved(now)) == 3
        assert await store.paused() and not await store.claim(now)
        await store.set_paused(False)
        assert await deliver_one(store, bot, now)
        assert await deliver_one(store, bot, now)
        assert "Test · первый обход" in bot.send_message.await_args.args[1]
        assert not await store.claim(now)
        (problem,) = await store.delivery_problems()
        assert problem.message_id == 42 and problem.status == "unknown"
        async with db() as session:
            assert not (await session.execute(text("PRAGMA foreign_key_check"))).all()
            assert await session.scalar(text("PRAGMA integrity_check")) == "ok"
    async with open_database(path) as db:
        assert not await deliver_one(Store(db, 101, profile), bot, now)
