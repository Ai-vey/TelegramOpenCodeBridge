#!/usr/bin/env python3
"""
Telegram -> OpenCode bridge.

Forwards messages from Telegram into a chosen OpenCode session via the local
HTTP API, waits for the agent to finish, and sends the reply back to Telegram.

Only Python 3.9+ and the standard library are required.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Paths / configuration
# ---------------------------------------------------------------------------

BOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BOT_DIR / "config.json"
EXAMPLE_CONFIG_PATH = BOT_DIR / "config.example.json"
LOG_PATH = BOT_DIR / "bot.log"

log = logging.getLogger("tg-opencode")


def load_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Не удалось прочитать {CONFIG_PATH}: {exc}") from exc
    elif EXAMPLE_CONFIG_PATH.exists():
        log.warning("config.json не найден — используем config.example.json как шаблон")
        cfg = json.loads(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))

    # Environment variables have priority over the config file.
    env_map = {
        "TELEGRAM_BOT_TOKEN": "telegram_token",
        "OPENCODE_BASE_URL": "opencode_url",
        "OPENCODE_SESSION_ID": "session_id",
        "OPENCODE_PASSWORD": "opencode_password",
        "TELEGRAM_ALLOWED_USERS": "allowed_users",
    }
    for env_name, key in env_map.items():
        value = os.getenv(env_name)
        if value:
            cfg[key] = value

    cfg["telegram_token"] = str(cfg.get("telegram_token", "")).strip()
    cfg["opencode_url"] = str(cfg.get("opencode_url", "")).rstrip("/")
    cfg["session_id"] = str(cfg.get("session_id", "")).strip()
    cfg["opencode_password"] = str(cfg.get("opencode_password", "")).strip()
    cfg["proxy"] = str(cfg.get("proxy", "") or os.getenv("HTTPS_PROXY") or "").strip()

    cfg["allowed_users"] = _parse_ids(cfg.get("allowed_users", []))
    cfg["wait_timeout"] = int(cfg.get("wait_timeout", 600))
    cfg["poll_interval"] = float(cfg.get("poll_interval", 2.0))
    cfg["message_prefix"] = str(
        cfg.get("message_prefix", "[Telegram · {user}] {text}")
    )
    return cfg


def _parse_ids(value: Any) -> List[int]:
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        return [int(x) for x in value.replace(";", ",").split(",") if x.strip().isdigit()]
    if isinstance(value, list):
        return [int(x) for x in value if str(x).strip().lstrip("-").isdigit()]
    return []


def read_service_password() -> str:
    """OpenCode stores the local service password in ~/.config/opencode/service.json."""
    config_home = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    service_file = config_home / "opencode" / "service.json"
    if service_file.exists():
        try:
            data = json.loads(service_file.read_text(encoding="utf-8"))
            if data.get("password"):
                return str(data["password"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось прочитать %s: %s", service_file, exc)
    return ""


def discover_base_url() -> str:
    """Find the running OpenCode service URL."""
    # 1. Ask the bundled CLI (it knows how the desktop app registered the service).
    try:
        root = Path(os.getenv("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        cli_dir = root / "ai.opencode.desktop" / "cli"
        cli_candidates = list(cli_dir.glob("*/opencode-cli.exe")) if cli_dir.exists() else []
        if cli_candidates:
            cli = max(cli_candidates, key=lambda p: str(p))
            proc = subprocess.run(
                [str(cli), "api", "get", "/api/info"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                info = json.loads(proc.stdout)
                for url in info.get("urls", []):
                    if url.startswith("http"):
                        return url.rstrip("/")
    except Exception as exc:  # noqa: BLE001
        log.debug("CLI discovery failed: %s", exc)

    # 2. Fall back to the default local port.
    return "http://127.0.0.1:28894"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

class ApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def http_json(
    url: str,
    method: str = "GET",
    payload: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 30,
) -> Any:
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise ApiError(exc.code, body[:500]) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Сеть недоступна: {exc.reason}") from exc

    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


class OpenCode:
    def __init__(self, base_url: str, password: str, session_id: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}"}

    def request(self, method: str, path: str, payload: Any = None, timeout: int = 30) -> Any:
        url = self.base_url + path
        return http_json(url, method, payload, self.headers, timeout)

    def check(self) -> Dict[str, Any]:
        return self.request("GET", "/api/info", timeout=10) or {}

    def get_session(self) -> Dict[str, Any]:
        return (self.request("GET", f"/api/session/{self.session_id}") or {}).get("data", {})

    def create_session(self, title: str = "Telegram bridge") -> str:
        # Inherit the current session's model/agent so a new session doesn't
        # fall back to a global model that may be unavailable or out of credits.
        payload: Dict[str, Any] = {"title": title}
        try:
            current = self.get_session()
            if current.get("model"):
                payload["model"] = current["model"]
            if current.get("agent"):
                payload["agent"] = current["agent"]
        except Exception as exc:  # noqa: BLE001
            log.debug("Не удалось унаследовать настройки сессии: %s", exc)
        result = self.request("POST", "/api/session", payload)
        return result["data"]["id"]

    def interrupt(self) -> Any:
        return self.request("POST", f"/api/session/{self.session_id}/interrupt")

    def send(self, text: str) -> float:
        """Queue a user message, start the agent, return its creation timestamp."""
        result = self.request(
            "POST",
            f"/api/session/{self.session_id}/prompt",
            {"text": text},
            timeout=30,
        )
        return float(result["data"]["time"]["created"])

    def wait_idle(self, timeout: int) -> None:
        """Block until the agent in this session stops (204 No Content)."""
        self.request(
            "POST",
            f"/api/experimental/session/{self.session_id}/wait",
            None,
            timeout=timeout,
        )

    def collect_reply(self, since: float) -> tuple:
        """Return (text, error) for messages produced after `since`."""
        result = self.request(
            "GET", f"/api/session/{self.session_id}/message?limit=50"
        ) or {}
        texts: List[str] = []
        errors: List[str] = []
        for msg in result.get("data", []):
            if float(msg.get("time", {}).get("created", 0)) < since:
                continue
            error = msg.get("error")
            if error and error.get("message"):
                errors.append(str(error["message"]))
            if msg.get("type") != "assistant":
                continue
            for part in msg.get("content", []):
                if part.get("type") == "text" and part.get("text", "").strip():
                    texts.append(part["text"])
        return "\n\n".join(texts).strip(), "\n".join(dict.fromkeys(errors)).strip()

    def ask(self, text: str, since_timeout: int, poll_interval: float) -> str:
        since = self.send(text)
        deadline = time.time() + since_timeout
        last_error: Optional[Exception] = None
        while time.time() < deadline:
            try:
                self.wait_idle(timeout=min(60, max(5, int(deadline - time.time()))))
                reply, provider_error = self.collect_reply(since)
                if reply:
                    return reply
                if provider_error:
                    return f"⚠️ OpenCode сообщил об ошибке:\n{provider_error}"
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                log.debug("wait/collect: %s", exc)
            time.sleep(poll_interval)
        if last_error:
            log.warning("Не удалось дождаться ответа: %s", last_error)
            return f"❌ Не удалось дождаться ответа: {last_error}"
        return ""


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

class Telegram:
    MAX_MESSAGE_LEN = 4000

    def __init__(self, token: str, proxy: str = "") -> None:
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"
        self.offset = 0
        if proxy:
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            self.opener = urllib.request.build_opener(handler)
        else:
            self.opener = urllib.request.build_opener()

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: int = 40) -> Any:
        url = f"{self.base}/{method}"
        data = None
        if params is not None:
            data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        req.add_header("Accept", "application/json")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise ApiError(exc.code, body[:500]) from exc
        if not result.get("ok"):
            raise RuntimeError(f"Telegram API: {result}")
        return result.get("result")

    def get_updates(self) -> List[Dict[str, Any]]:
        params = {
            "offset": self.offset,
            "timeout": 25,
            "allowed_updates": ["message"],
        }
        updates = self.call("getUpdates", params, timeout=35) or []
        for update in updates:
            self.offset = max(self.offset, update["update_id"] + 1)
        return updates

    def send_text(self, chat_id: int, text: str, parse_mode: Optional[str] = None) -> None:
        for chunk in self._split(text):
            params: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if parse_mode:
                params["parse_mode"] = parse_mode
            self.call("sendMessage", params, timeout=20)

    def send_photo(self, chat_id: int, path: str, caption: str = "") -> None:
        """Upload a local image with sendPhoto (multipart/form-data)."""
        boundary = "----OpenCodeBotBoundary7MA4YWxk"
        file_path = Path(path)
        body = bytearray()

        def field(name: str, value: str) -> None:
            body.extend(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
            )

        field("chat_id", str(chat_id))
        if caption:
            field("caption", caption)
        body.extend(
            (
                f"--{boundary}\r\n"
                f"Content-Disposition: form-data; name=\"photo\"; filename=\"{file_path.name}\"\r\n"
                "Content-Type: image/jpeg\r\n\r\n"
            ).encode()
        )
        body.extend(file_path.read_bytes())
        body.extend(f"\r\n--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            f"{self.base}/sendPhoto", data=bytes(body), method="POST"
        )
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        with self.opener.open(req, timeout=40) as resp:
            result = json.loads(resp.read().decode("utf-8", "replace"))
        if not result.get("ok"):
            raise RuntimeError(f"Telegram API: {result}")

    @classmethod
    def _split(cls, text: str) -> List[str]:
        if len(text) <= cls.MAX_MESSAGE_LEN:
            return [text] if text else [""]
        chunks: List[str] = []
        while text:
            if len(text) <= cls.MAX_MESSAGE_LEN:
                chunks.append(text)
                break
            cut = text.rfind("\n", 0, cls.MAX_MESSAGE_LEN)
            if cut < cls.MAX_MESSAGE_LEN // 2:
                cut = cls.MAX_MESSAGE_LEN
            chunks.append(text[:cut])
            text = text[cut:].lstrip("\n")
        return chunks


# ---------------------------------------------------------------------------
# Bot logic
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "Привет! Я пересылаю сообщения в чат OpenCode и возвращаю ответ.\n\n"
    "Команды:\n"
    "/start, /help — это сообщение\n"
    "/session — текущая сессия OpenCode\n"
    "/new — создать новую сессию и переключиться на неё\n"
    "/status — проверить связь с OpenCode\n"
    "/stop — прервать текущую генерацию\n"
    "/id — показать ваш Telegram ID\n\n"
    "Всё остальное отправляется как запрос в OpenCode."
)


class Bridge:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        if not cfg["telegram_token"]:
            raise RuntimeError(
                "Не задан TELEGRAM_BOT_TOKEN. Укажите его в config.json или в переменной окружения."
            )
        password = cfg["opencode_password"] or read_service_password()
        if not password:
            raise RuntimeError(
                "Не найден пароль OpenCode. Укажите его в config.json / OPENCODE_PASSWORD "
                "или создайте ~/.config/opencode/service.json"
            )
        base_url = cfg["opencode_url"] or discover_base_url()
        self.oc = OpenCode(base_url, password, cfg["session_id"])
        self.tg = Telegram(cfg["telegram_token"], cfg.get("proxy", ""))
        if not self.oc.session_id:
            raise RuntimeError("Не задан ID сессии OpenCode (session_id / OPENCODE_SESSION_ID)")

    def run(self) -> None:
        info = self.oc.check()
        log.info(
            "OpenCode %s @ %s, сессия %s",
            info.get("version", "?"),
            self.oc.base_url,
            self.oc.session_id,
        )
        log.info("Telegram бот запущен. Ожидаю сообщения...")
        while True:
            try:
                updates = self.tg.get_updates()
                for update in updates:
                    msg = update.get("message") or {}
                    if msg.get("text"):
                        self.handle_message(msg)
            except KeyboardInterrupt:
                log.info("Остановлено пользователем")
                return
            except Exception as exc:  # noqa: BLE001
                log.exception("Ошибка в цикле: %s", exc)
                time.sleep(5)

    def handle_message(self, msg: Dict[str, Any]) -> None:
        chat = msg["chat"]
        chat_id = int(chat["id"])
        user_id = int(msg["from"]["id"])
        text = msg["text"].strip()
        allowed = self.cfg["allowed_users"]
        # Only the whitelisted user in their private chat may drive this session.
        if allowed and (
            chat.get("type") != "private"
            or user_id not in allowed
            or chat_id not in allowed
        ):
            log.warning("Отказ: чат %s (%s), пользователь %s", chat_id, chat.get("type"), user_id)
            self.tg.send_text(chat_id, "Этот бот доступен только в моём личном диалоге.")
            return

        try:
            if text.startswith("/"):
                self.handle_command(chat_id, user_id, text)
                return

            user = msg["from"].get("username") or msg["from"].get("first_name") or str(user_id)
            prompt = self.cfg["message_prefix"].format(user=user, text=text)
            log.info("Запрос от %s: %s", user, text[:120])
            self.tg.send_text(chat_id, "⏳ Отправляю в OpenCode...")

            reply = self.oc.ask(
                prompt,
                since_timeout=self.cfg["wait_timeout"],
                poll_interval=self.cfg["poll_interval"],
            )
            if reply:
                self.tg.send_text(chat_id, reply)
            else:
                self.tg.send_text(chat_id, "OpenCode не вернул текстовый ответ. Проверьте сессию.")
        except Exception as exc:  # noqa: BLE001
            log.exception("Ошибка обработки сообщения: %s", exc)
            self.tg.send_text(chat_id, f"❌ Ошибка: {exc}")

    def handle_command(self, chat_id: int, user_id: int, text: str) -> None:
        command = text.split()[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            self.tg.send_text(chat_id, HELP_TEXT)
        elif command == "/id":
            self.tg.send_text(chat_id, f"Ваш ID: {user_id}\nID чата: {chat_id}")
        elif command == "/session":
            try:
                session = self.oc.get_session()
                title = session.get("title") or "без названия"
                self.tg.send_text(
                    chat_id,
                    f"Текущая сессия: {self.oc.session_id}\nНазвание: {title}",
                )
            except Exception as exc:  # noqa: BLE001
                self.tg.send_text(chat_id, f"❌ Не удалось получить сессию: {exc}")
        elif command == "/new":
            try:
                new_id = self.oc.create_session()
                self.oc.session_id = new_id
                self.cfg["session_id"] = new_id
                self.tg.send_text(chat_id, f"✅ Новая сессия: {new_id}")
            except Exception as exc:  # noqa: BLE001
                self.tg.send_text(chat_id, f"❌ Не удалось создать сессию: {exc}")
        elif command == "/status":
            try:
                info = self.oc.check()
                session = self.oc.get_session()
                self.tg.send_text(
                    chat_id,
                    f"✅ OpenCode {info.get('version', '?')} доступен\n"
                    f"Адрес: {self.oc.base_url}\n"
                    f"Сессия: {self.oc.session_id}\n"
                    f"Статус: {session.get('status', {}).get('type', 'unknown')}",
                )
            except Exception as exc:  # noqa: BLE001
                self.tg.send_text(chat_id, f"❌ OpenCode недоступен: {exc}")
        elif command == "/stop":
            try:
                self.oc.interrupt()
                self.tg.send_text(chat_id, "🛑 Сигнал прерывания отправлен.")
            except Exception as exc:  # noqa: BLE001
                self.tg.send_text(chat_id, f"❌ Не удалось прервать: {exc}")
        else:
            self.tg.send_text(chat_id, "Неизвестная команда. Напишите /help.")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
        ],
    )


def main() -> int:
    setup_logging()
    try:
        cfg = load_config()
        Bridge(cfg).run()
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001
        log.critical("Запуск не удался: %s", exc)
        log.debug("Подробности:", exc_info=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
