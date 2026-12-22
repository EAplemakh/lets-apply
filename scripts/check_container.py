"""Build and run an isolated Compose project without host config, Telegram or networking."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import asyncio
import os
from datetime import datetime, UTC
from pathlib import Path
from lets_apply.database import open_database
from lets_apply.demo import publications
from lets_apply.store import Store
from lets_apply.profile import EXAMPLE, load_profile
from sqlalchemy import text

async def run():
    assert os.getuid() != 0
    assert not {'BOT_TOKEN', 'OWNER_ID'} & os.environ.keys()
    assert {p.name for p in Path('/app').iterdir()} <= {
        '.venv', 'lets_apply', 'profile.example.yaml', 'data'
    }
    assert all(p.suffix == '.py' for p in Path('lets_apply').rglob('*') if p.is_file())
    assert not Path('/app/secrets').exists()
    path = Path('data/lets_apply.sqlite')
    now = datetime(2026, 12, 22, tzinfo=UTC)
    mode = Path('/config/mode').read_text()
    async with open_database(path) as sessions:
        store = Store(sessions, 101, load_profile(EXAMPLE))
        if mode == 'seed':
            item, = await store.ingest(publications('ready', now), now)
            assert await store.mark(item, 'saved')
        elif mode == 'empty':
            assert await store.stopped()
            assert not await store.saved(now)
        else:
            assert len((await store.saved(now))[0].snapshot.links) == 2
            if mode == 'erase':
                await store.erase()
        async with sessions() as session:
            assert await session.scalar(text("PRAGMA integrity_check")) == "ok"
            assert not (await session.execute(text("PRAGMA foreign_key_check"))).all()
    print(mode, 'ok')

asyncio.run(run())
"""


def check(work: Path) -> None:
    for name in (
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        "pyproject.toml",
        "uv.lock",
        "profile.example.yaml",
        ".python-version",
    ):
        shutil.copy(ROOT / name, work)
    for source in (ROOT / "lets_apply").rglob("*.py"):
        target = work / source.relative_to(ROOT)
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy(source, target)
    for name in (
        ".env",
        "profile.yaml",
        "feeds.yaml",
        ".local-notes/note",
        "data/db.sqlite",
        "logs/output.log",
        "backups/archive.fernet",
        "resume.pdf",
        "lets_apply/.env",
    ):
        target = work / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text("SYNTHETIC=canary")
    for folder in ("private/config", "private/data", "private/restore", "secrets"):
        (work / folder).mkdir(parents=True, mode=0o700)
    (work / "private/config/probe.py").write_text(PROBE)
    (work / "offline.yaml").write_text(
        "services:\n  bot:\n    restart: 'no'\n    network_mode: none\n"
        "    environment:\n      PYTHONPATH: /app\n"
        "    command: [python, /config/probe.py]\n"
    )
    project = "letsapply-test-" + uuid4().hex[:10]
    env = dict(
        os.environ,
        APP_UID=str(os.getuid() or 10001),
        APP_GID=str(os.getgid() or 10001),
        APP_HOME="./private",
        KEY_DIR="./secrets",
        BACKUP_DIR="./backups",
    )
    command = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        project,
        "-f",
        "compose.yaml",
        "-f",
        "offline.yaml",
    ]

    def compose(*args: str) -> str:
        result = subprocess.run(
            [*command, *args], cwd=work, env=env, text=True, stdout=subprocess.PIPE, check=True
        )
        return result.stdout.strip()

    def probe(mode: str) -> None:
        (work / "private/config/mode").write_text(mode)
        print(compose("run", "--rm", "-T", "bot"), flush=True)

    def maintenance(*args: str) -> str:
        return compose("run", "--rm", "-T", "backup", *args)

    compose("--profile", "maintenance", "config", "--quiet")
    try:
        compose("build", "bot")
        assert "Закладок 1" in compose(
            "run", "--rm", "-T", "bot", "python", "-m", "lets_apply.offline"
        )
        mode = work / "private/config/mode"
        mode.write_text("seed")
        compose("up", "--detach", "--no-build", "bot")
        compose("wait", "bot")
        assert "seed ok" in compose("logs", "bot")
        mode.write_text("reopen")
        compose("restart", "bot")
        compose("wait", "bot")
        assert "reopen ok" in compose("logs", "bot")
        print("seed and restart ok", flush=True)
        maintenance("keygen")
        archive = maintenance("create")
        assert archive.endswith(".fernet")
        maintenance("restore", "backups/" + archive)
        (work / "private/data").rename(work / "private/original")
        (work / "private/restore").rename(work / "private/data")
        probe("restored")
        probe("erase")
        probe("empty")
    finally:
        compose("--profile", "maintenance", "down", "--rmi", "all")


if __name__ == "__main__":
    if sys.flags.optimize:
        raise SystemExit("Run without -O")
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))
