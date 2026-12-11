"""One-record in-memory bootstrap. This module never persists credentials."""

import faulthandler
import json
import logging
import re
import sys
import threading
import traceback
from contextlib import contextmanager
from dataclasses import replace
from typing import BinaryIO, ClassVar, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pcintel.config import Settings

MAX_BOOTSTRAP_BYTES = 16_384
PROVIDERS = Literal["openai", "deepseek", "anthropic", "xai", "compatible", "ollama", "local_compatible"]


class StartupError(RuntimeError):
    MESSAGES: ClassVar = {
        "telegram_auth": "Telegram отклонил токен. Проверьте значение из @BotFather.",
        "telegram_network": "Контейнер не смог связаться с Telegram. Токен не проверен; повторите с той же конфигурацией.",
        "telegram_timeout": "Telegram не ответил вовремя. Токен не проверен; повторите с той же конфигурацией.",
        "telegram_dns": "Контейнер не смог разрешить api.telegram.org через DNS. Токен не проверен; проверьте сеть Docker/VPN.",
        "telegram_tls": "Не удалось проверить защищённое соединение с Telegram. Проверьте время и доверенные сертификаты; TLS не отключайте.",
        "telegram_connect": "Контейнер не смог установить соединение с Telegram:443. Токен не проверен; проверьте сеть Docker/VPN.",
        "duplicate": "Этот бот уже запущен. Сначала остановите другую копию.",
        "model": "Для совместимого провайдера укажите ID модели.",
        "provider_selection": "Выберите AI-провайдера в мастере запуска.",
        "telegram_request": "Telegram не смог выполнить проверку бота. Повторите запуск позже.",
        "database": "Не удалось подключиться к базе. Проверьте состояние контейнера PostgreSQL.",
        "migration": "Не удалось применить миграции базы. Данные не удалены; проверьте состояние PostgreSQL.",
        "telegram_setup": "Telegram не принял настройку меню бота. Повторите запуск позже.",
        "polling": "Не удалось запустить получение сообщений Telegram. Проверьте другую копию бота и подключение.",
        "settings": "Некорректны публичные настройки запуска. Проверьте числовые параметры конфигурации.",
    }

    def __init__(self, code: str, *, stage: str | None = None):
        self.code = code if code in self.MESSAGES else "unexpected"
        self.stage = stage if stage in STARTUP_STAGES else None
        super().__init__(self.MESSAGES.get(self.code, "Не удалось запустить Parley. Повторите настройку."))


class BootstrapError(ValueError):
    """Public bootstrap failure with a fixed reason; never stores rejected input."""

    MESSAGES: ClassVar = {
        "bootstrap_empty": "Мастер не передал конфигурацию приложению. Повторите запуск start.bat/start.sh.",
        "bootstrap_size": "Сообщение конфигурации превышает допустимый размер. Повторите ввод.",
        "bootstrap_frame": "Сообщение конфигурации не завершено. Повторите запуск мастера.",
        "bootstrap_encoding": "Кодировка конфигурации не UTF-8. Обновите файлы Windows-мастера и повторите запуск.",
        "bootstrap_json": "Не удалось прочитать JSON конфигурации из stdin. Обновите файлы мастера запуска.",
        "bootstrap_version": "Версия конфигурации мастера несовместима с приложением. Пересоберите образы.",
        "bootstrap_schema": "Структура конфигурации мастера не соответствует приложению. Пересоберите образы.",
        "bootstrap_providers": "Список AI-провайдеров передан в неверном формате; требуется JSON-массив. Обновите мастер запуска.",
        "bootstrap_token": "Формат Telegram Bot Token неверен. Скопируйте токен целиком из @BotFather без пробелов.",
        "bootstrap_key": "API-ключ выбранного облачного провайдера пуст или содержит недопустимые переводы строки.",
        "bootstrap_routing": "Параметры основного и резервного AI-провайдеров несовместимы. Повторите выбор в мастере.",
        "bootstrap_read": "Не удалось получить конфигурацию через stdin. Повторите запуск мастера.",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "bootstrap_schema"
        super().__init__(self.MESSAGES[self.code])


STARTUP_STAGES = frozenset({
    "bootstrap", "settings", "provider_configuration", "provider_models", "provider_pull",
    "local_info", "application", "canary", "telegram_getme", "database", "migration",
    "provider_check", "telegram_setup", "polling",
})


class StartupPhaseError(RuntimeError):
    """Carries a cause in memory only; all public representations are fixed-safe."""

    def __init__(self, stage: str, failure: Exception):
        self.stage = stage if stage in STARTUP_STAGES else "application"
        self.failure = failure
        super().__init__("Ошибка этапа запуска; подробности доступны по безопасному коду.")

    def __repr__(self):
        return f"StartupPhaseError(stage={self.stage!r})"


@contextmanager
def startup_phase(stage: str):
    """Tag a synchronous/await-containing scope without exposing its exception."""
    failure = None
    try:
        yield
    except StartupPhaseError:
        raise
    except Exception as error:  # noqa: BLE001 - convert all stage failures to safe public diagnostics
        failure = StartupPhaseError(stage, error)
    if failure:
        raise failure from None


def _startup_failure(error: Exception, stage: str) -> tuple[Exception, str]:
    safe_stage = stage if stage in STARTUP_STAGES else "application"
    for _ in range(8):
        if not isinstance(error, StartupPhaseError):
            break
        safe_stage = error.stage if error.stage in STARTUP_STAGES else safe_stage
        error = error.failure
    if isinstance(error, StartupError) and error.stage in STARTUP_STAGES:
        safe_stage = error.stage
    return error, safe_stage


def startup_exit_code(error: Exception, stage: str = "application") -> int:
    """Only a failed read-only Telegram identity check is a network retry signal."""
    error, stage = _startup_failure(error, stage)
    if stage == "telegram_getme" and isinstance(error, StartupError) and error.code in {
        "telegram_network", "telegram_timeout", "telegram_dns", "telegram_tls", "telegram_connect",
    }:
        return 3
    return 2


def format_startup_error(error: Exception, stage: str) -> str:
    """Describe the failing phase using only trusted codes and fixed messages."""
    from pcintel.llm import ProviderError

    error, safe_stage = _startup_failure(error, stage)
    if isinstance(error, BootstrapError):
        code = error.code if error.code in BootstrapError.MESSAGES else "bootstrap_schema"
        message = BootstrapError.MESSAGES[code]
        safe_stage = "bootstrap"
    elif isinstance(error, StartupError):
        code = error.code if error.code in StartupError.MESSAGES else "unexpected"
        message = StartupError.MESSAGES.get(code, "Не удалось запустить Parley. Повторите настройку.")
        safe_stage = error.stage if error.stage in STARTUP_STAGES else safe_stage
    elif isinstance(error, ProviderError):
        code = error.code if error.code in ProviderError.MESSAGES else "unavailable"
        message = ProviderError.MESSAGES[code]
    else:
        families = {ValueError: "value_error", TypeError: "type_error", OSError: "os_error", RuntimeError: "runtime_error"}
        code = "unexpected_" + families.get(type(error), "error")
        message = "Не удалось выполнить этот этап запуска. Повторите запуск; код ошибки можно сообщить без ключей."
    return f"[stage={safe_stage}; code={code}] {message}"


class BootstrapModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class TelegramSecrets(BootstrapModel):
    bot_token: str = Field(repr=False, min_length=20, max_length=256)


class ProviderSecrets(BootstrapModel):
    provider: PROVIDERS
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", repr=False, max_length=4096)
    base_url: str | None = Field(default=None, max_length=500)


class LLMSecrets(BootstrapModel):
    active_provider: Literal["off", "openai", "deepseek", "anthropic", "xai", "compatible", "ollama", "local_compatible"] = "off"
    providers: list[ProviderSecrets] = Field(default_factory=list, max_length=2, repr=False)
    fallback_enabled: bool = False


class RuntimeBootstrap(BootstrapModel):
    version: Literal[1]
    telegram: TelegramSecrets = Field(repr=False)
    llm: LLMSecrets = Field(default_factory=LLMSecrets, repr=False)
    live_smoke: bool = False

    def secrets(self) -> list[str]:
        return [self.telegram.bot_token, *(item.api_key for item in self.llm.providers)]

    def apply(self, settings: Settings) -> Settings:
        from pcintel.llm import MODEL_CATALOG, ProviderConfig

        configs = []
        for item in self.llm.providers:
            model = item.model or str(MODEL_CATALOG.get(item.provider, {}).get("recommended", ""))
            if not model:
                raise StartupError("model")
            configs.append(ProviderConfig(item.provider, model, item.api_key, item.base_url or None))
        active = next((item for item in configs if item.provider == self.llm.active_provider), None)
        return replace(
            settings, bot_token=self.telegram.bot_token,
            llm_enabled=active is not None, llm_provider=self.llm.active_provider,
            llm_providers=configs, llm_fallback_enabled=self.llm.fallback_enabled,
            llm_api_key=active.api_key if active else "", llm_model=active.model if active else "",
            llm_base_url=active.base_url or settings.llm_base_url if active else settings.llm_base_url,
        )


def read_bootstrap(stream: BinaryIO) -> RuntimeBootstrap:
    """Read one LF-delimited UTF-8 JSON message; never wait for stream EOF."""
    failure = None
    try:
        record = stream.readline(MAX_BOOTSTRAP_BYTES + 1)
    except OSError:
        failure = BootstrapError("bootstrap_read")
    if failure:
        raise failure
    if not record:
        raise BootstrapError("bootstrap_empty")
    if len(record) > MAX_BOOTSTRAP_BYTES:
        raise BootstrapError("bootstrap_size")
    if not record.endswith(b"\n"):
        raise BootstrapError("bootstrap_frame")
    try:
        # A UTF-8 BOM may be sent by a Windows writer. It is framing metadata,
        # stripped only at the record boundary, never from credential contents.
        data = json.loads(record.decode("utf-8-sig"))
    except UnicodeError:
        failure = BootstrapError("bootstrap_encoding")
    except (ValueError, RecursionError):
        failure = BootstrapError("bootstrap_json")
    if failure:
        raise failure
    if not isinstance(data, dict):
        raise BootstrapError("bootstrap_schema")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise BootstrapError("bootstrap_version")
    try:
        runtime = RuntimeBootstrap.model_validate(data)
    except ValidationError as error:
        locations = [item["loc"] for item in error.errors(include_input=False, include_context=False, include_url=False)]
        reason = "bootstrap_schema"
        if any(location[:2] == ("telegram", "bot_token") for location in locations):
            reason = "bootstrap_token"
        elif any(location[:2] == ("llm", "providers") for location in locations):
            reason = "bootstrap_providers"
        failure = BootstrapError(reason)
    if failure:
        raise failure
    if not re.fullmatch(r"[1-9]\d{4,19}:[A-Za-z0-9_-]{20,100}", runtime.telegram.bot_token):
        raise BootstrapError("bootstrap_token")
    names = [item.provider for item in runtime.llm.providers]
    if len(set(names)) != len(names):
        raise BootstrapError("bootstrap_routing")
    if runtime.llm.active_provider == "off":
        if names or runtime.llm.fallback_enabled:
            raise BootstrapError("bootstrap_routing")
    elif runtime.llm.active_provider not in names:
        raise BootstrapError("bootstrap_routing")
    local = {"ollama", "local_compatible"}
    if any(not item.api_key and item.provider not in local for item in runtime.llm.providers):
        raise BootstrapError("bootstrap_key")
    if runtime.llm.active_provider in local and (
        runtime.llm.fallback_enabled or any(name not in local for name in names)
    ):
        raise BootstrapError("bootstrap_routing")
    if runtime.llm.fallback_enabled and len(names) != 2:
        raise BootstrapError("bootstrap_routing")
    if any("\x00" in secret or "\n" in secret or "\r" in secret for secret in runtime.secrets()):
        raise BootstrapError("bootstrap_key")
    return runtime


def install_runtime_safety(secrets: list[str]):
    """Redact before handlers format records; never include raw provider exceptions."""
    variants = {value for secret in secrets if secret for value in (
        secret, quote(secret, safe=""), json.dumps(secret, ensure_ascii=True)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1], repr(secret)[1:-1],
    )}

    def redact(value):
        result = str(value)
        for secret in sorted(variants, key=len, reverse=True):
            result = result.replace(secret, "[REDACTED]")
        return re.sub(r"/bot\d+:[A-Za-z0-9_-]+", "/bot[REDACTED]", result)

    old_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = old_factory(*args, **kwargs)
        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    logging.setLogRecordFactory(factory)
    for name in ("httpx", "httpcore", "aiohttp.client"):
        logging.getLogger(name).setLevel(logging.WARNING)
    sys.excepthook = lambda _kind, _value, _tb: print(
        "Приложение остановлено из-за ошибки. Ключи не выведены.", file=sys.stderr,
    )
    threading.excepthook = lambda _args: print("Ошибка фоновой задачи.", file=sys.stderr)
    if faulthandler.is_enabled():
        faulthandler.disable()
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # type: ignore[attr-defined]
    except (ImportError, OSError, ValueError):
        pass
