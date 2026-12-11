import argparse
import asyncio
import json
import sys
from pathlib import Path

from aiogram import Bot
from aiogram.types import BotCommand, MenuButtonCommands
from alembic import command
from alembic.config import Config

from pcintel.config import Settings
from pcintel.db import Database
from pcintel.service import ContactService


def migrate(database_url=None):
    config = Config("alembic.ini")
    if database_url:
        config.attributes["database_url"] = database_url
    command.upgrade(config, "head")


async def configure_bot(bot: Bot):
    """Publish the same shortcuts shown in the inline navigation."""
    await bot.set_my_commands([
        BotCommand(command=command_name, description=description)
        for command_name, description in (
            ("start", "Открыть Parley"), ("menu", "Главное меню"),
            ("import", "Загрузить контакты"), ("search", "Найти человека"),
            ("discover", "Вспомнить знакомых"), ("stats", "Моя адресная книга"),
            ("settings", "Настройки"), ("help", "Помощь"),
        )
    ])
    await bot.set_my_description(
        "Parley — твоя память о людях. Собирает контакты из телефона, таблиц и Telegram, "
        "помогает найти знакомого и сохранить детали знакомства. Твоя база доступна только тебе."
    )
    await bot.set_my_short_description("Твоя память о людях: контакты, поиск и заметки о знакомых.")
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


def main():
    parser = argparse.ArgumentParser(description="Personal Contact Intelligence")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    commands.add_parser("bot")
    launch_parser = commands.add_parser("launch", help="Memory-only stdin bootstrap used by start.bat/start.sh")
    launch_parser.add_argument("--bootstrap-lines", action="store_true", help="Bounded Bash input frame")
    models_parser = commands.add_parser("launcher-models", help="List active provider model IDs using stdin credentials")
    models_parser.add_argument("--bootstrap-lines", action="store_true", help="Bounded Bash input frame")
    models_parser.add_argument("--recommended", action="store_true", help="Select a recommendation from actual available IDs")
    for name in ("launcher-local-info", "launcher-pull"):
        local_parser = commands.add_parser(name)
        local_parser.add_argument("--bootstrap-lines", action="store_true")
        if name == "launcher-pull":
            local_parser.add_argument("--confirm-download", action="store_true")
    smoke = commands.add_parser("launch-smoke", help="Synthetic no-network memory/bootstrap security check")
    smoke.add_argument("--hold-seconds", type=int, default=0)
    smoke.add_argument("--bootstrap-lines", action="store_true", help="Bounded Bash input frame")
    commands.add_parser("scheduler", help="Run a reminder worker without a Telegram poller")
    demo = commands.add_parser("demo")
    demo.add_argument("--owner", type=int, default=10001)
    imp = commands.add_parser("import")
    imp.add_argument("filename")
    imp.add_argument("--owner", type=int, required=True)
    imp.add_argument("--region", default=None)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--owner", type=int, required=True)
    args = parser.parse_args()
    strict = args.command in {"launch", "launch-smoke", "launcher-models", "launcher-local-info", "launcher-pull"}
    if strict:
        from pcintel.runtime import (
            StartupError,
            format_startup_error,
            install_runtime_safety,
            read_bootstrap,
            startup_exit_code,
        )
        stage = "bootstrap"
        try:
            if getattr(args, "bootstrap_lines", False):
                from io import BytesIO

                from pcintel.launcher_protocol import encode_lines
                frame = (json.dumps(encode_lines(sys.stdin.buffer), ensure_ascii=False) + "\n").encode("utf-8")
                runtime = read_bootstrap(BytesIO(frame))
            else:
                runtime = read_bootstrap(sys.stdin.buffer)
            install_runtime_safety(runtime.secrets())
            stage = "settings"
            settings = Settings.from_env(load_file=False, include_secrets=False)
            if args.command == "launcher-local-info":
                stage = "local_info"
                from pcintel.local_models import print_local_info
                print_local_info()
                return
            if args.command in {"launcher-models", "launcher-pull"}:
                stage = "provider_configuration"
                from pcintel.llm import PROVIDERS, ProviderConfig
                selected = next(
                    (item for item in runtime.llm.providers if item.provider == runtime.llm.active_provider), None,
                )
                if selected is None:
                    raise StartupError("provider_selection")
                provider = PROVIDERS[selected.provider](ProviderConfig(
                    selected.provider, selected.model, selected.api_key, selected.base_url or None,
                ))
                if args.command == "launcher-pull":
                    stage = "provider_pull"
                    from pcintel.local_models import pull_selected
                    pull_selected(provider, consent=args.confirm_download)
                    return
                stage = "provider_models"
                models = list(dict.fromkeys(model for model in provider.list_supported_models()[:100]
                                            if not any(secret and secret in model for secret in runtime.secrets())))
                if args.recommended:
                    models = [provider.recommended_model(models)]
                for model in models:
                    print(model)
                return
            stage = "provider_configuration"
            settings = runtime.apply(settings)
            from pcintel.launch import run_application, run_canary
            if args.command == "launch-smoke":
                stage = "canary"
                asyncio.run(run_canary(settings, args.hold_seconds))
            else:
                stage = "application"
                asyncio.run(run_application(settings, strict=True, live_smoke=runtime.live_smoke))
        except KeyboardInterrupt:
            print("Parley остановлен. Данные сохранены.")
            return
        except Exception as error:  # noqa: BLE001 - strict sanitized startup boundary
            print(format_startup_error(error, stage), file=sys.stderr)
            raise SystemExit(startup_exit_code(error, stage)) from None
        return
    settings = Settings.from_env()
    if args.command in {"bot", "scheduler"} and not settings.bot_token:
        parser.error("Используйте start.bat/start.sh для скрытого ввода токена. Для автономной проверки: pcintel demo.")
    if args.command == "scheduler" and not settings.scheduler_enabled:
        parser.error("Планировщик отключён настройкой SCHEDULER_ENABLED")
    if args.command in {"bot", "scheduler"}:
        from pcintel.launch import run_application
        from pcintel.runtime import install_runtime_safety
        install_runtime_safety([settings.bot_token, settings.llm_api_key])
        asyncio.run(run_application(settings, worker_only=args.command == "scheduler"))
        return
    migrate(settings.database_url)
    if args.command == "migrate":
        print("Миграции выполнены")
        return
    db = Database(settings.database_url)
    service = ContactService(db, settings)
    if args.command == "import":
        path = Path(args.filename)
        if path.stat().st_size > settings.max_upload_bytes:
            parser.error("Файл превышает MAX_UPLOAD_BYTES")
        print(
            json.dumps(
                service.import_file(args.owner, path.name, path.read_bytes(), args.region), ensure_ascii=False
            )
        )
    elif args.command == "search":
        print(json.dumps(service.search(args.owner, args.query), ensure_ascii=False, indent=2))
    elif args.command == "demo":
        path = Path("fixtures/owner_a.csv")
        if not path.exists():
            parser.error("Создайте fixtures командой python fixtures/generate.py")
        print(json.dumps(service.import_file(args.owner, path.name, path.read_bytes()), ensure_ascii=False))
        print(
            json.dumps(
                service.search(args.owner, "Найди у меня кого-нибудь из фондов"), ensure_ascii=False, indent=2
            )
        )


if __name__ == "__main__":
    main()
