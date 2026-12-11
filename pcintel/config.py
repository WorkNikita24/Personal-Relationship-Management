import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from dotenv import load_dotenv

if TYPE_CHECKING:
    from pcintel.llm import ProviderConfig


@dataclass
class Settings:
    bot_token: str = field(default="", repr=False)
    database_url: str = field(default="sqlite:///data/contacts.db", repr=False)
    max_upload_bytes: int = 10_000_000
    default_region: str | None = None
    llm_enabled: bool = False
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    llm_provider: str = "compatible"
    llm_providers: list["ProviderConfig"] = field(default_factory=list, repr=False)
    llm_fallback_enabled: bool = False
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 30

    @classmethod
    def from_env(cls, *, load_file: bool = True, include_secrets: bool = True):
        if load_file:
            load_dotenv()
        return cls(
            bot_token=os.getenv("BOT_TOKEN", "") if include_secrets else "",
            database_url=os.getenv("DATABASE_URL", "sqlite:///data/contacts.db"),
            max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", "10000000")),
            default_region=os.getenv("DEFAULT_REGION") or None,
            llm_enabled=os.getenv("LLM_ENABLED", "false").lower() == "true",
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
            llm_api_key=os.getenv("LLM_API_KEY", "") if include_secrets else "",
            llm_model=os.getenv("LLM_MODEL", ""),
            llm_provider=os.getenv("LLM_PROVIDER", "compatible"),
            scheduler_enabled=os.getenv("SCHEDULER_ENABLED", "true").lower() == "true",
            scheduler_interval_seconds=int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "30")),
        )
