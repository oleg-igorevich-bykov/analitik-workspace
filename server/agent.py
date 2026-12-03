import json
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from .http import events, http

PRESETS = {
    "custom": {"name": "Свой сервер", "url": "http://127.0.0.1:11434/v1", "model": ""},
    "alibaba": {"name": "Alibaba", "url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "zai": {"name": "Z.ai", "url": "https://api.z.ai/api/paas/v4", "model": "glm-4.6"},
    "deepseek": {"name": "DeepSeek", "url": "https://api.deepseek.com", "model": "deepseek-flash"},
    "gemini": {"name": "Gemini", "url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-2.5-flash"},
}


@dataclass
class ToolPresentation:
    message: dict
    display: dict


def completion(profile, messages, tools, cancelled, delta):
    url = profile["url"].rstrip("/")
    address = urlsplit(url)
    if address.scheme not in {"https", "http"} or not address.hostname or address.username or address.fragment or address.query:
        raise ValueError("Укажите базовый URL API без учётных данных и параметров.")
    if not profile["model"].strip():
        raise ValueError("Укажите имя модели.")
    if profile.get("key") and address.scheme != "https" and address.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Для передачи API-ключа по сети требуется HTTPS.")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = {"model": profile["model"], "messages": messages, "tools": tools, "stream": True}
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if profile.get("key"):
        headers["Authorization"] = "Bearer " + profile["key"]
    answer = {"role": "assistant", "content": None}
    calls = {}
    ended = False
    with http(url, headers=headers, body=json.dumps(payload, ensure_ascii=False).encode(), timeout=100) as response:
        if response.headers.get_content_type() == "application/json":
            choice = json.load(response)["choices"][0]
            message = choice["message"]
            delta(message.get("content") or "")
            return message
        for line in events(response):
            if cancelled.is_set():
                raise InterruptedError()
            if line == "[DONE]":
                break
            packet = json.loads(line)
            if packet.get("error"):
                raise ValueError(str(packet["error"])[:600])
            if not packet.get("choices"):
                continue
            choice = packet["choices"][0]
            ended = ended or bool(choice.get("finish_reason"))
            part = choice["delta"]
            for key in ("content", "reasoning_content"):
                if text := part.get(key):
                    answer[key] = (answer.get(key) or "") + text
                    if key == "content":
                        delta(text)
            for call in part.get("tool_calls", []):
                entry = calls.setdefault(call["index"], {"id": "", "type": "function",
                                                            "function": {"name": "", "arguments": ""}})
                if call.get("id"):
                    entry["id"] = call["id"]
                for key, chunk in call.get("function", {}).items():
                    if key in entry["function"] and chunk:
                        entry["function"][key] += chunk
                if call.get("extra_content"):
                    entry["extra_content"] = call["extra_content"]
    if not ended:
        raise ValueError("Модель закрыла поток до завершения ответа.")
    if calls:
        answer["tool_calls"] = [entry for _, entry in sorted(calls.items())]
    return answer


def schema(name, description, parameters):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


def run(profile, messages, tools, execute, emit, cancelled):
    messages = list(messages)
    for _ in range(12):
        if cancelled.is_set():
            raise InterruptedError()
        answer = completion(profile, messages, tools, cancelled, lambda text: emit("text", {"text": text}) if text else None)
        messages.append(answer)
        calls = answer.get("tool_calls") or []
        if not calls:
            if not answer.get("content"):
                raise ValueError("Модель вернула пустой ответ.")
            return messages
        for call in calls:
            if cancelled.is_set():
                raise InterruptedError()
            call_id, name = call["id"], call["function"]["name"]
            if not call_id:
                raise ValueError("Модель вернула вызов без tool_call_id.")
            raw = call["function"]["arguments"]
            try:
                args = json.loads(raw or "{}")
                if not isinstance(args, dict):
                    raise ValueError("Аргументы должны быть объектом JSON.")
            except ValueError as error:
                args = {"error": str(error)}
                failed = True
            else:
                failed = False
            emit("tool", {"id": call_id, "name": name, "args": args})
            try:
                if failed:
                    raise ValueError(args["error"])
                result = execute(name, args)
            except (ValueError, OSError, KeyError, TypeError) as error:
                result, failed = {"error": str(error)[:800]}, True
            shown = result.display if isinstance(result, ToolPresentation) else None
            result = result.message if isinstance(result, ToolPresentation) else result
            output = json.dumps(result, ensure_ascii=False)
            if len(output) > 14500:
                result = {"truncated": True, "excerpt": output[:14000], "hint": "Уточните фильтр или запросите следующую страницу."}
                output = json.dumps(result, ensure_ascii=False)
            emit("result", {"id": call_id, "result": shown if shown is not None else result, "error": failed})
            messages.append({"role": "tool", "tool_call_id": call_id, "content": output})
    raise ValueError("Достигнут предел вызовов инструментов. Уточните вопрос, чтобы продолжить.")


def verify_model(profile, cancelled):
    value = "AN-" + secrets.token_hex(5)
    used = False
    def execute(name, args):
        nonlocal used
        if name != "read_control" or args:
            raise ValueError("Разрешён read_control без аргументов.")
        used = True
        return {"control": value}
    tools = [schema("read_control", "Прочитать случайное контрольное значение",
                    {"type": "object", "properties": {}, "additionalProperties": False})]
    output = run(profile, [{"role": "user", "content": "Вызови read_control и верни точное значение поля control."}],
                 tools, execute, lambda *_: None, cancelled)
    if not used or value not in output[-1]["content"]:
        raise ValueError("Модель не использовала контрольный результат инструмента.")
