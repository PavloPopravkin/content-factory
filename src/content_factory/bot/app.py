"""ASGI service for the Telegram webhook and one background pump."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import ssl

from fastapi import FastAPI
import httpx

from ..config import load_tenant
from ..shabbat import baseline
from ..storage import Store
from .dbutil import pump_lock
from .gateway import Gateway, build_router
from .telegram_io import HttpTelegramIO
from .voice import LocalSpeech

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BotSettings:
    db: Path = Path(".cf/content_factory.sqlite3")
    tenants_root: Path = Path("tenants")
    media_dir: Path = Path(".cf/bot-media")
    telegram_api_url: str = "https://api.telegram.org"
    telegram_ca_file: Path | None = None
    speech_url: str | None = None
    pump_interval: float = 2.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.pump_interval) or self.pump_interval <= 0:
            raise ValueError("CF_BOT_PUMP_INTERVAL must be a positive number of seconds")
        for name, value in (("CF_TELEGRAM_API_URL", self.telegram_api_url), ("CF_SPEECH_URL", self.speech_url)):
            if value is None:
                continue
            url = httpx.URL(value)
            if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
                raise ValueError(f"{name} must be an HTTP(S) base URL")

    @classmethod
    def from_env(cls) -> "BotSettings":
        ca_file = os.getenv("CF_TELEGRAM_CA_FILE")
        return cls(
            db=Path(os.getenv("CF_DB", str(cls.db))),
            tenants_root=Path(os.getenv("CF_TENANTS_ROOT", str(cls.tenants_root))),
            media_dir=Path(os.getenv("CF_BOT_MEDIA_DIR", str(cls.media_dir))),
            telegram_api_url=os.getenv("CF_TELEGRAM_API_URL", cls.telegram_api_url),
            telegram_ca_file=Path(ca_file) if ca_file else None,
            speech_url=os.getenv("CF_SPEECH_URL", os.getenv("CF_WHISPER_URL")),  # the old name: stands not yet updated
            pump_interval=float(os.getenv("CF_BOT_PUMP_INTERVAL", str(cls.pump_interval))),
        )


def create_app(settings: BotSettings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or BotSettings.from_env()
        baseline()  # an installation without its Shabbat places file does not start
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        verify = ssl.create_default_context(cafile=str(config.telegram_ca_file)) if config.telegram_ca_file else True
        with (pump_lock(config.db), Store(config.db) as store,
              httpx.Client(timeout=20, trust_env=False, verify=verify) as client):
            store.migrate()
            tokens: dict[str, str] = {}
            tenants = {}
            for (bot_id,) in store.db.execute("SELECT bot_id FROM bot_binding WHERE mode='webhook'"):
                binding = store.get_bot(bot_id)
                if not os.getenv(binding.token_ref):
                    raise ValueError(f"missing environment variable {binding.token_ref}")
                tokens[bot_id] = os.environ[binding.token_ref]
                for slug in binding.tenant_slugs:
                    if slug not in tenants:
                        tenant = load_tenant(config.tenants_root / slug / "tenant.yaml")
                        if tenant.slug != slug:
                            raise ValueError(f"tenant slug differs from directory name: {slug}")
                        tenants[slug] = tenant
            io = HttpTelegramIO(client, tokens.__getitem__, base_url=config.telegram_api_url)
            speech = LocalSpeech(client, config.speech_url) if config.speech_url else None
            app.state.gateway = Gateway(store, tenants, io, secrets=os.environ.__getitem__,
                                        media_dir=config.media_dir, defer_processing=True)

            # SQLite connections stay on the threads that opened them. Only the worker calls external services.
            loop = asyncio.get_running_loop()
            worker = ExitStack()

            def start_pump() -> Gateway:
                pump_store = worker.enter_context(Store(config.db))
                gateway = Gateway(pump_store, tenants, io, secrets=os.environ.__getitem__,
                                  media_dir=config.media_dir, transcriber=speech)
                gateway.start()
                return gateway

            stop = asyncio.Event()
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="bot-pump") as executor:
                try:
                    gateway = await loop.run_in_executor(executor, start_pump)

                    async def pump_loop() -> None:
                        while not stop.is_set():
                            try:
                                await loop.run_in_executor(executor, gateway.pump)
                            except Exception:
                                log.exception("bot pump failed")
                            try:
                                await asyncio.wait_for(stop.wait(), timeout=config.pump_interval)
                            except TimeoutError:
                                pass

                    task = asyncio.create_task(pump_loop())
                    try:
                        yield
                    finally:
                        stop.set()
                        await task
                finally:
                    await loop.run_in_executor(executor, worker.close)

    app = FastAPI(lifespan=lifespan)
    app.include_router(build_router(lambda: app.state.gateway))
    return app


app = create_app()
