"""Telegram export projections over ijson, HTMLParser and zipfile.

No media is fetched or extracted to disk. Display names never create stable
Telegram identities; messages without a verified sender ID remain raw evidence.
"""

from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import stat
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

import ijson
from ijson.common import ObjectBuilder

if TYPE_CHECKING:
    from pcintel.importers import ParsedRecord, ParsedRecords


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "".join(part if isinstance(part, str) else _text(part.get("text"))
                       for part in value if isinstance(part, (str, dict))).strip()
    return ""


def _local_facts(content: str):
    facts: dict[str, list[str]] = {"notes": [content]} if content else {}
    metadata: dict[str, dict[str, Any]] = {}
    grant = re.search(r"\bгрант[а-яё]*\b", content, re.IGNORECASE)
    if grant:
        facts["topic"] = ["Гранты"]
        metadata["topic"] = {"method": "DIRECT", "confidence": 1.0, "quote": grant.group()}
    affiliation = re.search(r"\b(?:я|мы)\b[^.!?\n]{0,100}\b(?:в|из)\s+фонд[а-яё]*\b", content, re.IGNORECASE)
    if affiliation and not re.search(r"\bне\b", affiliation.group(), re.IGNORECASE):
        facts["possible_affiliation"] = ["Возможная связь с фондом"]
        metadata["possible_affiliation"] = {"method": "INFERRED", "confidence": .5, "quote": affiliation.group()}
    organization = re.search(
        r"\bя\s+(?:сейчас\s+)?работаю\s+в\s+((?:ООО|ПАО|АО|компании|организации|фонде|университете|банке)\s+[^.!?;\n]{1,100})",
        content, re.IGNORECASE,
    )
    if organization:
        facts["organization"] = [organization.group(1).strip()]
        metadata["organization"] = {"method": "DIRECT", "confidence": 1.0, "quote": organization.group()}
    return facts, metadata


def message_record(message: dict[str, Any], chat: dict[str, Any]) -> ParsedRecord:
    from pcintel.importers import ParsedRecord

    from_id = _text(message.get("from_id"))
    regular = message.get("type", "message") == "message"
    user = re.fullmatch(r"user([0-9]+)", from_id) if regular else None
    forwarded = any(message.get(key) for key in ("forwarded_from", "forwarded_from_id", "forwarded", "saved_from"))
    authored = bool(user and not forwarded)
    content = _message_text(message.get("text"))
    chat_id = _text(chat.get("id")) or "missing:" + _digest(chat)[:32]
    message_id = _text(message.get("id"))
    key = (f"telegram:chat:{chat_id}:message:{message_id}" if message_id else
           f"telegram:chat:{chat_id}:message:missing:{_digest(message)}")
    interaction = {
        "text": content, "date": message.get("date"), "date_unixtime": message.get("date_unixtime"),
        "chat_id": chat_id, "chat_name": _text(chat.get("name")), "chat_type": _text(chat.get("type")),
        "message_id": message_id, "from_id": from_id, "from_name": _text(message.get("from")),
        "type": message.get("type", "message"), "authored": authored, "is_forwarded": forwarded,
        "reply_to_message_id": message.get("reply_to_message_id"),
        "forwarded_from": message.get("forwarded_from"), "forwarded_from_id": message.get("forwarded_from_id"),
        "saved_from": message.get("saved_from"), "actor_id": message.get("actor_id"),
        "action": message.get("action"), "author": message.get("author"),
        "username": message.get("from_username") or message.get("username"),
    }
    facts, metadata = _local_facts(content) if authored else ({}, {})
    return ParsedRecord(
        source_key=key, name=_text(message.get("from") or message.get("actor")),
        telegram_ids=[user.group(1)] if user else [],
        usernames=[_text(interaction["username"])] if user and interaction["username"] else [],
        facts=facts, fact_metadata=metadata, raw={"chat": chat, "message": message},
        category="DIRECT" if chat.get("type") in {"personal_chat", "private", "saved_messages"} else "DISCOVERED",
        interaction=interaction, raw_only=not bool(user),
    )


def json_records(data: bytes, limit: int) -> ParsedRecords:
    """Two bounded streaming passes; never construct the full message array."""
    from pcintel.importers import ParsedRecords, _contact_record, _ImportFailure

    scalar_events = {"string", "number", "boolean", "null"}
    chat_prefixes = {"chats.list.item", "chats.item", "left_chats.list.item", "left_chats.item"}
    singles: dict[str, Any] = {}
    chats: dict[str, list[dict[str, Any]]] = {prefix: [] for prefix in chat_prefixes}
    current: dict[str, Any] | None = None
    current_prefix = ""
    participant_builder: ObjectBuilder | None = None
    participant_target: tuple[dict[str, Any], str] | None = None
    participant_depth = 0
    recognized = False
    for prefix, event, value in ijson.parse(io.BytesIO(data), use_float=True):
        if participant_builder is None and event in {"start_map", "start_array"}:
            target = current if current is not None else singles
            field_name = prefix[len(current_prefix) + 1:] if current_prefix and prefix.startswith(current_prefix + ".") else prefix
            if field_name in {"participants", "users", "members"}:
                participant_builder, participant_target, participant_depth = ObjectBuilder(), (target, field_name), 0
        if participant_builder is not None:
            participant_builder.event(event, value)
            if event in {"start_map", "start_array"}:
                participant_depth += 1
            elif event in {"end_map", "end_array"}:
                participant_depth -= 1
            if participant_depth == 0 and participant_target is not None:
                participant_value = participant_builder.value
                if isinstance(participant_value, (list, dict)) and len(participant_value) > limit:
                    raise _ImportFailure(f"В списке участников больше {limit} записей.")
                participant_target[0][participant_target[1]] = participant_value
                participant_builder, participant_target = None, None
            continue
        if prefix in chat_prefixes and event == "start_map":
            current, current_prefix = {}, prefix
            chats[prefix].append(current)
            recognized = True
            if sum(map(len, chats.values())) > limit:
                raise _ImportFailure(f"В экспорте больше {limit} чатов.")
        elif prefix == current_prefix and event == "end_map":
            current, current_prefix = None, ""
        elif current is not None and prefix.startswith(current_prefix + ".") and event in scalar_events:
            field_name = prefix[len(current_prefix) + 1:]
            if "." not in field_name and field_name != "messages":
                current[field_name] = value
        elif prefix in {"id", "name", "type"} and event in scalar_events:
            singles[prefix] = value
        if prefix in {"messages", "contacts.list", "list", "chats.list", "chats", "left_chats.list"} and event == "start_array":
            recognized = True
        if prefix == "" and event == "start_array":
            recognized = True
    if not recognized:
        raise _ImportFailure("В JSON не найдены контакты или сообщения Telegram Desktop.")
    fallback = hashlib.sha256(data).hexdigest()[:32]
    missing_ids = False
    for group_prefix, group in {"single": [singles], **chats}.items():
        for index, chat in enumerate(group):
            if not _text(chat.get("id")):
                chat["id"] = f"missing:{fallback}:{group_prefix}:{index}"
                chat["id_is_export_namespace"] = True
                missing_ids = True
    records = ParsedRecords()
    indexes = dict.fromkeys(chat_prefixes, -1)
    contact_prefixes = {"contacts.list.item", "list.item", "item"}
    message_prefixes = {"messages.item", *(prefix + ".messages.item" for prefix in chat_prefixes)}
    builder: ObjectBuilder | None = None
    build_prefix = ""
    depth = 0
    for prefix, event, value in ijson.parse(io.BytesIO(data), use_float=True):
        if builder is None and prefix in chat_prefixes and event == "start_map":
            indexes[prefix] += 1
        if builder is None and prefix in contact_prefixes | message_prefixes and event == "start_map":
            builder, build_prefix, depth = ObjectBuilder(), prefix, 0
        if builder is None:
            continue
        builder.event(event, value)
        if event in {"start_map", "start_array"}:
            depth += 1
        elif event in {"end_map", "end_array"}:
            depth -= 1
        if depth:
            continue
        obj = builder.value
        if build_prefix in contact_prefixes and not any(key in obj for key in ("from_id", "actor_id", "text")):
            record = _contact_record(obj)
        else:
            chat = singles
            for group_prefix in chat_prefixes:
                if build_prefix.startswith(group_prefix + ".messages"):
                    chat = chats[group_prefix][indexes[group_prefix]]
                    break
            record = message_record(obj, chat)
        if record is not None:
            records.append(record)
            if len(records) > limit:
                raise _ImportFailure(f"В файле больше {limit} записей. Разделите экспорт на несколько файлов.")
        builder = None
    records.total_count = len(records)
    if any(record.raw_only for record in records):
        records.warnings.append("Сообщения без стабильного ID автора, служебные записи и каналы сохранены как исходные сведения, без создания людей.")
    if missing_ids and any(record.interaction and record.raw["chat"].get("id_is_export_namespace") for record in records):
        records.warnings.append("В части экспорта нет ID чата: использовано пространство этого файла, а не выдуманный Telegram ID.")
    return records


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str]
    children: list[Any] = field(default_factory=list)

    def classes(self):
        return set(self.attrs.get("class", "").split())

    def text(self) -> str:
        if self.tag in {"script", "style"}:
            return ""
        return "".join(item if isinstance(item, str) else item.text() for item in self.children)

    def find(self, class_name: str, *, exclude_forwarded=False):
        for item in self.children:
            if not isinstance(item, _Node):
                continue
            if exclude_forwarded and "forwarded" in item.classes():
                continue
            if class_name in item.classes():
                return item
            found = item.find(class_name, exclude_forwarded=exclude_forwarded)
            if found:
                return found
        return None

    def links(self):
        for item in self.children:
            if isinstance(item, _Node):
                if item.tag == "a":
                    yield item.attrs.get("href", "")
                yield from item.links()


class _TelegramHTML(HTMLParser):
    def __init__(self, limit):
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.stack: list[_Node] = []
        self.messages: list[dict[str, Any]] = []
        self.header: list[str] = []
        self.header_depth = 0
        self.outside_depth = 0
        self.chat_id = ""
        self.previous_sender: dict[str, Any] = {}
        self.node_count = 0

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        classes = set(attrs.get("class", "").split())
        if tag in {"br", "hr"}:
            if self.stack:
                self.stack[-1].children.append("\n")
            return
        if tag in {"img", "meta", "link", "input", "source", "wbr", "area", "base", "embed"}:
            return
        if not self.stack:
            self.outside_depth += 1
            if "page_header" in classes:
                self.header_depth = self.outside_depth
            if attrs.get("data-chat-id"):
                self.chat_id = attrs["data-chat-id"]
            if tag != "div" or "message" not in classes or not attrs.get("id", "").startswith("message"):
                return
        node = _Node(tag, attrs)
        self.node_count += 1
        if self.node_count > max(5000, self.limit * 100) or len(self.stack) >= 128:
            raise ValueError("HTML-экспорт имеет слишком сложную вложенность.")
        if self.stack:
            self.stack[-1].children.append(node)
        self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        if tag in {"br", "hr", "img", "meta", "link", "input", "source", "wbr", "area", "base", "embed"}:
            self.handle_starttag(tag, attrs)
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self.stack:
            self.stack[-1].children.append(data)
        elif self.header_depth:
            self.header.append(data)

    def handle_endtag(self, tag):
        if not self.stack:
            if self.header_depth == self.outside_depth:
                self.header_depth = 0
            self.outside_depth = max(0, self.outside_depth - 1)
            return
        matches = [index for index, node in enumerate(self.stack) if node.tag == tag]
        if not matches:
            return
        matched = matches[-1]
        root = self.stack[0]
        del self.stack[matched:]
        if not self.stack:
            self._message(root)
            self.outside_depth = max(0, self.outside_depth - 1)

    def _message(self, node):
        from pcintel.importers import _ImportFailure

        sender = node.find("from_name", exclude_forwarded=True)
        text = node.find("text")
        date = node.find("date", exclude_forwarded=True)
        reply = node.find("reply_to")
        forwarded = node.find("forwarded")
        message: dict[str, Any] = {
            "id": node.attrs["id"][len("message"):],
            "type": "service" if "service" in node.classes() else "message",
            "text": text.text().strip() if text else (node.text().strip() if "service" in node.classes() else ""),
            "date": date.attrs.get("title") if date else None,
        }
        if sender:
            message["from"] = sender.text().strip()
            author = node.attrs.get("data-from-id") or node.attrs.get("data-user-id") or sender.attrs.get("data-user-id")
            for href in sender.links():
                match = re.fullmatch(r"tg://user\?id=([0-9]+)", href)
                if match:
                    author = match.group(1)
            if author and re.fullmatch(r"(?:user)?[0-9]+", author):
                message["from_id"] = "user" + author.removeprefix("user")
            self.previous_sender = {key: message[key] for key in ("from", "from_id") if key in message}
        elif "joined" in node.classes():
            message.update(self.previous_sender)
        if forwarded:
            original = forwarded.find("from_name")
            message["forwarded_from"] = original.text().strip() if original else "Неизвестный исходный автор"
            message["forwarded"] = True
        if reply:
            for href in reply.links():
                match = re.search(r"(?:go_to_message|#message)(-?[0-9]+)$", href)
                if match:
                    message["reply_to_message_id"] = match.group(1)
                    break
        if message["date"]:
            try:
                message["date"] = datetime.strptime(message["date"], "%d.%m.%Y %H:%M:%S UTC%z").isoformat()
            except ValueError:
                pass  # Retain the supplied date text instead of inventing its timezone.
        self.messages.append(message)
        if len(self.messages) > self.limit:
            raise _ImportFailure(f"В HTML больше {self.limit} сообщений. Разделите экспорт.")


def html_records(data: bytes, limit: int, *, namespace="") -> ParsedRecords:
    from pcintel.importers import ParsedRecords, _ImportFailure

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _ImportFailure("HTML Telegram должен быть в UTF-8. Попробуйте JSON-экспорт.") from None
    parser = _TelegramHTML(limit)
    parser.feed(text)
    parser.close()
    if not parser.messages:
        raise _ImportFailure("В HTML не найдены сообщения Telegram Desktop. Отправьте messages.html или ZIP всего экспорта.")
    name = " ".join("".join(parser.header).split()) or "HTML-переписка"
    scope = namespace or hashlib.sha256(data).hexdigest()[:32]
    chat = {"id": parser.chat_id or "html:" + _digest({"scope": scope, "name": name})[:32],
            "name": name, "type": "html_export", "id_is_export_namespace": not bool(parser.chat_id)}
    records = ParsedRecords(message_record(message, chat) for message in parser.messages)
    if any(record.raw_only for record in records):
        records.warnings.append("HTML не содержит стабильные ID части авторов. Их сообщения сохранены без объединения людей по имени; JSON предпочтительнее.")
    return records


def zip_records(data: bytes, limit: int, max_bytes: int) -> ParsedRecords:
    from pcintel.importers import ParsedRecords, _ImportFailure

    records = ParsedRecords()
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise _ImportFailure("Повреждённый ZIP-архив Telegram.") from None
    with archive:
        members = archive.infolist()
        if len(members) > 10_000:
            raise _ImportFailure("В ZIP слишком много файлов. Экспортируйте переписку без медиа.")
        total, paths = 0, set()
        selected = []
        for member in members:
            path = member.filename.replace("\\", "/")
            parts = path.split("/")
            mode = member.external_attr >> 16
            if (path.startswith("/") or ".." in parts or ":" in path or "\x00" in member.orig_filename
                    or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR})):
                raise _ImportFailure("ZIP содержит небезопасные пути или ссылки.")
            normalized = posixpath.normpath(path).casefold()
            if normalized in paths and not member.is_dir():
                raise _ImportFailure("ZIP содержит повторяющиеся пути файлов.")
            paths.add(normalized)
            if member.flag_bits & 1:
                raise _ImportFailure("ZIP защищён паролем. Экспортируйте данные без шифрования архива.")
            extension = posixpath.splitext(path)[1].casefold()
            if extension in {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"}:
                raise _ImportFailure("Вложенные архивы в Telegram ZIP не поддерживаются.")
            total += member.file_size
            if total > max_bytes or member.file_size > max_bytes:
                raise _ImportFailure("Распакованный ZIP превышает лимит. Экспортируйте выбранный чат без медиа.")
            if member.file_size > 1_000_000 and member.file_size > max(1, member.compress_size) * 200:
                raise _ImportFailure("ZIP имеет подозрительно высокую степень сжатия.")
            if not member.is_dir() and extension in {".json", ".html", ".htm"}:
                selected.append(member)
        json_members = [member for member in selected if member.filename.casefold().endswith(".json")]
        # JSON and HTML in the same archive commonly duplicate the same history.
        selected = json_members or selected
        for member in sorted(selected, key=lambda item: item.filename.casefold()):
            with archive.open(member) as stream:
                content = stream.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise _ImportFailure("Файл внутри ZIP превышает лимит импорта.")
            try:
                parsed = (json_records(content.removeprefix(b"\xef\xbb\xbf"), limit) if member in json_members else
                          html_records(content, limit, namespace=posixpath.dirname(member.filename.replace("\\", "/"))))
            except _ImportFailure:
                if posixpath.basename(member.filename).casefold() in {"result.json", "messages.html", "messages.htm"}:
                    raise
                records.warnings.append("Один вспомогательный файл архива не содержит поддерживаемых сообщений и пропущен.")
                continue
            records.extend(parsed)
            records.warnings.extend(parsed.warnings)
            if len(records) > limit:
                raise _ImportFailure(f"В ZIP больше {limit} записей. Разделите экспорт.")
    if not records:
        raise _ImportFailure("В ZIP не найдены JSON или HTML переписки Telegram Desktop.")
    records.total_count = len(records)
    records.warnings = list(dict.fromkeys(records.warnings))[:20]
    return records
