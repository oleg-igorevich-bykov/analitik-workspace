from contextlib import contextmanager
import json
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .context_window import CONTEXT_DEFAULTS, ContextWindow, context_profile, preview_result
from .http import events, http, json_http
from .llm_exchange import ATTEMPT, linked_supplements, observing
from .mcp import MCPToolError, error_message, execution_limit_exceeded, transport_error_kind
from .pii_text import PiiPreparationError
from .tool_reports import ReplyStream, TurnToolResults, reported_failure

PRESETS = {
    "custom": {"name": "Свой сервер", "url": "http://127.0.0.1:11434/v1", "model": ""},
    "alibaba": {"name": "Alibaba", "url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "zai": {"name": "Z.ai", "url": "https://api.z.ai/api/paas/v4", "model": "glm-4.6"},
    "deepseek": {"name": "DeepSeek", "url": "https://api.deepseek.com", "model": "deepseek-flash"},
    "gemini": {"name": "Gemini", "url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-2.5-flash"},
}
for preset in PRESETS.values():
    preset.update(CONTEXT_DEFAULTS)
    preset["context_mode"] = "auto"


@dataclass
class ToolPresentation:
    message: dict
    display: dict


class Paused(Exception):
    pass


class Completion(dict):
    def __init__(self, message, prompt_tokens):
        super().__init__(message)
        self.prompt_tokens = prompt_tokens


@dataclass
class ModelRequest:
    feedback_id: str | None = None
    last_sse_at: str | None = None
    last_fragment: str | None = None
    finish_reason: str | None = None
    done: bool = False


TOOL_LIMIT = MAX_TOOL_LIMIT = 600
MODEL_READ_TIMEOUT = 300
REMOTE_TOOLS = {"rlm_projects", "rlm_start", "rlm_help", "rlm_execute", "rlm_end", "get_metadata", "execute_query"}
SIGNATURE_ERROR = re.compile(r"typeerror: .* (?:missing .* argument|takes .* argument|got multiple values)")
RESULT_TYPE_ERROR = re.compile(
    r"(?:attributeerror: .* object has no attribute|"
    r"typeerror: .* (?:is not subscriptable|indices must be|is not iterable)|keyerror: slice)"
)


def completion_address(profile):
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
    return url


def request_headers(profile):
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if profile.get("key"):
        headers["Authorization"] = "Bearer " + profile["key"]
    return headers


def provider_counter(profile):
    settings = context_profile(profile)
    if settings["tokenizer"] != "vllm":
        return None
    url = completion_address(profile).removesuffix("/chat/completions").removesuffix("/v1") + "/tokenize"
    available = True

    def count(messages, tools):
        nonlocal available
        if not available:
            return None
        try:
            with observing():
                result = json_http(url, headers={**request_headers(profile), "Accept": "application/json"},
                                   payload={"model": profile["model"], "messages": messages, "tools": tools,
                                            "add_generation_prompt": True}, timeout=8)
            return result.get("count") if isinstance(result, dict) else None
        except PiiPreparationError:
            raise
        except (OSError, ValueError):
            available = False
            return None

    return count


@contextmanager
def open_completion(url, headers, payload, observe_attempt):
    for include_options in (True, False):
        attempt = ModelRequest()
        body = payload if include_options else {key: value for key, value in payload.items() if key != "stream_options"}
        try:
            with observing() as exchange:
                try:
                    response = http(url, headers=headers, body=json.dumps(body, ensure_ascii=False).encode(),
                                    timeout=MODEL_READ_TIMEOUT)
                except HTTPError as error:
                    with error:
                        if error.headers is not None:
                            attempt.feedback_id = error.headers.get("X-VLLM-Feedback-ID")
                        status = error.code
                        failure = error.read(4096 if include_options and status in (400, 422) else 65_536)
                        if exchange:
                            exchange.packet(failure, 'http_error')
                        if include_options and status in (400, 422) and b"stream_options" in failure.lower():
                            continue
                    reasons = {
                        401: "Проверьте ключ API.", 403: "Проверьте права доступа к модели.",
                        404: "Проверьте URL API и имя модели.", 429: "Провайдер ограничил частоту запросов."
                    }
                    note = reasons.get(status, "Провайдер отклонил запрос к модели.")
                    raise ValueError(f"HTTP {status}. {note}") from None
                with response:
                    attempt.feedback_id = response.headers.get("X-VLLM-Feedback-ID")
                    yield response, attempt
            return
        finally:
            observe_attempt(asdict(attempt))


def check_packet(packet):
    if not isinstance(packet, dict):
        raise ValueError("Провайдер вернул некорректный пакет ответа модели.")
    if failure := packet.get("error"):
        # A provider can include the full prompt or attached data in an error.
        details = str(failure).lower()
        known = {
            "enginecore": "Сбой вычислительного процесса модели (EngineCore).",
            "context_length_exceeded": "Сервер модели сообщил о превышении окна контекста.",
            "out of memory": "Серверу модели не хватило памяти.",
            "rate_limit": "Провайдер ограничил частоту запросов.",
        }
        message = next((label for code, label in known.items() if code in details),
                       "Провайдер сообщил об ошибке во время ответа модели.")
        raise ValueError(message)


def usage_tokens(packet):
    usage = packet.get("usage")
    value = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return value if type(value) is int and value > 0 else None


def completion(profile, messages, tools, cancelled, delta, observe_attempt=lambda *_: None):
    url = completion_address(profile)
    reserve = context_profile(profile)["response_reserve"]
    payload = {"model": profile["model"], "messages": messages, "tools": tools, "stream": True,
               "max_tokens": reserve, "stream_options": {"include_usage": True}}
    answer = {"role": "assistant", "content": None}
    calls = {}
    prompt_tokens = None
    with open_completion(url, request_headers(profile), payload, observe_attempt) as (response, attempt):
        if cancelled.is_set():
            raise InterruptedError()
        if response.headers.get_content_type() == "application/json":
            raw = response.read()
            if exchange := ATTEMPT.get():
                exchange.packet(raw)
            packet = json.loads(raw)
            check_packet(packet)
            choice = packet["choices"][0]
            message = choice["message"]
            attempt.finish_reason = choice.get("finish_reason") or None
            for key in ("content", "reasoning_content", "tool_calls"):
                if message.get(key):
                    attempt.last_fragment = key
            delta(message.get("content") or "")
            return Completion(message, usage_tokens(packet))
        for line in events(response):
            attempt.last_sse_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            if line == "[DONE]":
                attempt.done = True
            if cancelled.is_set():
                raise InterruptedError()
            if attempt.done:
                break
            packet = json.loads(line)
            check_packet(packet)
            prompt_tokens = usage_tokens(packet) or prompt_tokens
            if not packet.get("choices"):
                continue
            choice = packet["choices"][0]
            if reason := choice.get("finish_reason"):
                attempt.finish_reason = reason
            part = choice.get("delta") or {}
            for key in ("content", "reasoning_content"):
                if text := part.get(key):
                    attempt.last_fragment = key
                    answer[key] = (answer.get(key) or "") + text
                    if key == "content":
                        delta(text)
            for call in part.get("tool_calls") or ():
                attempt.last_fragment = "tool_calls"
                entry = calls.setdefault(call["index"], {"id": "", "type": "function",
                                                            "function": {"name": "", "arguments": ""}})
                if call.get("id"):
                    entry["id"] = call["id"]
                for key, chunk in call.get("function", {}).items():
                    if key in entry["function"] and chunk:
                        entry["function"][key] += chunk
                if call.get("extra_content"):
                    entry["extra_content"] = call["extra_content"]
        if not attempt.finish_reason:
            raise ValueError("Модель закрыла поток до завершения ответа.")
    if calls:
        answer["tool_calls"] = [entry for _, entry in sorted(calls.items())]
    return Completion(answer, prompt_tokens)


def schema(name, description, parameters):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


def call_keys(name, args):
    effective = args
    execution = None
    if name == "rlm_execute":
        effective = {key: value for key, value in args.items() if key not in {"sid", "session_id"}}
        code = args.get("code")
        if isinstance(code, str):
            execution = "rlm_code:" + sha256(code.encode("utf-8", errors="surrogatepass")).hexdigest()
    exact = sha256(json.dumps([name, effective], sort_keys=True).encode()).hexdigest()
    return exact, execution


def restore_failed_calls(failed_calls, events):
    restored = dict(failed_calls or {})
    executions = {}
    for event in events:
        data = event["data"]
        if event["kind"] == "tool" and data.get("name") == "rlm_execute":
            exact, execution = call_keys("rlm_execute", data["args"])
            if execution:
                executions[data["id"]] = execution
                if restored.get(exact, {}).get("execution_unknown"):
                    restored[execution] = restored.pop(exact)
        elif event["kind"] == "result" and (execution := executions.get(data.get("id"))):
            # Older checkpoints kept transport errors as plain text without an uncertainty flag.
            for result in (data.get("result"), data.get("full_result")):
                if not isinstance(result, dict):
                    continue
                unknown = result.get("execution_unknown") is True
                if not unknown and data.get("error"):
                    feedback, _ = tool_feedback("rlm_execute", result, None)
                    unknown = feedback.get("execution_unknown") is True
                if unknown:
                    restored[execution] = {"tool": "rlm_execute", "execution_unknown": True}
                    break
    return restored


def tool_feedback(name, result, error):
    reason = error_message(result.get("error") or "Инструмент вернул ошибку.")
    trace, _, server_hint = reason.partition("\nHINT:")
    quotes = [value.strip() for value in (server_hint, result.get("provider_hint"), result.get("hint"))
              if isinstance(value, str) and value.strip()]
    trace = trace.strip()
    if trace.startswith("Traceback"):
        trace = trace.rsplit("\n", 1)[-1].strip()
    lower = trace.casefold()
    kind = transport_error_kind(error) if name in REMOTE_TOOLS else None
    http_status = error.code if isinstance(error, HTTPError) and name in REMOTE_TOOLS else None
    # Some MCP implementations return a diagnostic from an upstream HTTP call as text.
    if not kind and name in REMOTE_TOOLS:
        if match := re.match(r"http error (\d{3})\b", lower):
            http_status = int(match[1])
        if re.match(r"http error (?:408|504)\b|timeouterror:|база не ответила за \d+ секунд", lower):
            kind = "timeout"
        elif re.match(r"http error 5\d\d\b", lower):
            kind = "server_error"
    hint = ""
    repeated = False
    if kind == "timeout":
        hint = "Истекло время ожидания. Для чтения проверь доступность источника или сузь объём."
    elif kind == "server_error":
        hint = "Сервер вернул HTTP 5xx. Для чтения проверь доступность источника или выбери другой способ чтения."
    elif kind == "connection_error":
        hint = "Не удалось получить ответ по соединению. Проверь доступность источника."
    elif name == "get_metadata" and ("неверный формат имени объекта" in lower or "неизвестный тип метаданных" in lower):
        kind, repeated = "invalid_arguments", True
        hint = ("Для поиска передай фрагмент имени или синонима в name_mask. "
                "В filter передай ПолноеИмя из результата Toolkit в формате Тип.Имя. "
                "Для meta_type используй префикс ПолноеИмя, например ПодпискаНаСобытие. "
                "Если тип неизвестен, сначала используй name_mask без meta_type.")
    elif name == "rlm_help" and isinstance(result.get("result"), dict) and result["result"].get("error"):
        kind, repeated = "invalid_help_request", True
        hint = ("Запроси меню доступных тем через rlm_help(format='compact') "
                "или справку по помощнику через rlm_help(helpers=[имя]). "
                "Для группы discovery используй category='discovery'.")
    elif name == "rlm_execute":
        if "unexpected keyword argument" in lower or SIGNATURE_ERROR.match(lower):
            kind, repeated = "signature", True
            hint = "Сверь сигнатуру помощника через rlm_help и исправь параметры вызова."
        elif RESULT_TYPE_ERROR.match(lower):
            kind, repeated = "result_type", True
            hint = ("Проверь форму выдачи через rlm_help или выведи type результата и его поля. "
                    "Итерируй list, у dict обращайся к ключам коллекции из сигнатуры.")
        elif re.match(r"(?:importerror: .* not allowed in the sandbox|permissionerror:)", lower):
            kind, repeated = "sandbox_restriction", True
            hint = ("Для поиска используй search или git_search, для чтения — read_file или read_procedure. "
                    "Проверь нужного помощника через rlm_help(helpers=[имя]).")
        elif "module_type='commonmodule'" in lower and "category='commonmodules'" in lower:
            kind, repeated = "invalid_arguments", True
            hint = "Следуй рекомендации MCP: используй find_module(category='CommonModules') без module_type='CommonModule'."
    unknown = name == "rlm_execute" and (result.get("execution_unknown") is True or
                                         kind in {"timeout", "server_error", "connection_error"})
    if unknown:
        kind = kind or "execution_unknown"
        guidance = ("Исход выполнения кода неизвестен. Не повторяй тот же код: "
                    "сначала проверь состояние отдельным чтением или выбери независимый источник.")
        hint = " ".join(part for part in (hint, guidance) if part)
    if not (kind or hint or quotes):
        return result, False
    feedback = {key: value for key, value in result.items() if key not in {"hint", "provider_hint"}}
    feedback.update(error=trace[:600], error_kind=kind or "tool_error")
    if hint:
        feedback["hint"] = hint
    if quotes:
        feedback["provider_hint"] = "\n".join(quote[:1200] for quote in quotes)[:1200]
    if http_status is not None:
        feedback["http_status"] = http_status
    if unknown:
        feedback["execution_unknown"] = True
    return feedback, repeated or unknown


def run(profile, messages, tools, execute, emit, cancelled, *,
        limit=TOOL_LIMIT, pending=None, save=lambda *_: None, prepare=lambda *_: None, resume_tools=(),
        preference=None, question="", context_stalled=None, failed_calls=None, tool_results=None,
        tool_correction=None, pii=None, prepare_arguments=None, supplements=None):
    system = messages[0] if messages and messages[0]["role"] == "system" else None
    messages = list(messages[1:] if system else messages)
    prefix = [message for message in (system, preference) if message is not None]
    raw_system, raw_preference = system, preference
    tool_tags = set()
    if pii:
        prefix = [pii.message(message) for message in prefix]
        messages = [pii.message(message) for message in messages]
        tools, tool_tags = pii.tools(tools)
        question = pii.text(question)
    context = ContextWindow(profile, tools, question, prefix, provider_counter(profile), pii.wire if pii else None)
    if context_stalled and context_stalled.get("profile") == context.profile:
        context.stalled = context_stalled.get("fingerprint")
    pending = list(pending or [])
    failed_calls = dict(failed_calls or {})
    if tool_results is None:
        tool_results = TurnToolResults()
    count = 0

    def checkpoint(kind, payload, finished=False):
        save(kind, payload, {"messages": messages, "pending": pending, "finished": finished,
                             "failed_calls": failed_calls, "tool_correction": tool_correction,
                             "context_stalled": {"profile": context.profile, "fingerprint": context.stalled}})

    def context_event(usage):
        checkpoint("context", usage)
        emit("context", usage)

    while True:
        if cancelled.is_set():
            raise InterruptedError()
        if not pending:
            items = supplements() if supplements else []
            if items:
                for item in items:
                    addition = {"role": "user", "content": item['text'], '_supplement': item['id']}
                    messages.append(pii.message(addition) if pii else addition)
                checkpoint('supplement', {'items': items})
                emit('supplement', {'items': [{'id': item['id']} for item in items]})
            if tool_correction:
                instruction = (tool_correction + " Продолжи исследование по фактическим результатам инструментов. "
                               "Используй уже найденные данные для следующего шага.")
                rules = (raw_system["content"] + "\n" if raw_system else "") + instruction
                context.prefix = [{"role": "system", "content": rules}, *([raw_preference] if raw_preference else [])]
                if pii:
                    context.prefix = [pii.message(message) for message in context.prefix]
            else:
                context.prefix = prefix
            messages, usage = context.prepare(messages)
            blocked = usage["input"] > context.budget
            context_event({**usage, "blocked": blocked})
            if blocked:
                raise Paused("Вопрос, вложения, инструкции и нужные результаты превышают входной бюджет "
                             f"модели ({usage['input']} из {context.budget} токенов). Сократите текст вопроса, "
                             "личный промпт или вложения либо выберите модель с большим окном.")
            if cancelled.is_set():
                raise InterruptedError()
            outgoing = [*context.prefix, *messages]
            allowed = pii.visible(outgoing, tools, tool_tags) if pii else set()
            publish = lambda text: emit("text", {"text": text})
            decoded_stream = pii.reply_stream(allowed, publish) if pii else None
            stream = ReplyStream(decoded_stream.write if decoded_stream else publish)
            with linked_supplements(tuple(message['_supplement'] for message in messages if '_supplement' in message)):
                answer = completion(profile, pii.wire(outgoing) if pii else outgoing, tools, cancelled, stream.write,
                                    lambda details: checkpoint("model_request", details))
            if actual := getattr(answer, "prompt_tokens", None):
                context_event({**usage, "input": actual, "source": "provider"})
            calls = answer.get("tool_calls") or []
            if not calls and not answer.get("content"):
                raise ValueError("Модель вернула пустой ответ.")
            if any(not call.get("id") for call in calls) or len({c["id"] for c in calls}) != len(calls):
                raise ValueError("Модель вернула некорректные идентификаторы вызовов.")
            step_info = {"calls": len(calls)}
            report = reported_failure(answer.get("content"))
            if report:
                verified, fact = tool_results.verify(report)
                if verified:
                    answer["content"] = fact
                    emit("text", {"text": fact})
                else:
                    step_info["unconfirmed_tool_error"] = report["tool_name"]
                    step_info["verification"] = fact
                    if not calls:
                        repeated = bool(tool_correction)
                        tool_correction = fact
                        checkpoint("model", step_info)
                        if repeated:
                            raise Paused(f"{fact} Модель повторно сообщила неподтверждённую ошибку. "
                                         "Поиск можно продолжить с сохранённого шага.")
                        continue
                    answer["content"] = None
            else:
                stream.flush()
                if decoded_stream:
                    decoded_stream.flush()
            tool_correction = None
            messages.append(pii.model_reply(answer, allowed) if pii else answer)
            pending = [{"call": {"id": call["id"], "function": {"name": call["function"]["name"],
                        "arguments": call["function"].get("arguments", "")}}, "step": secrets.token_hex(12), "started": False,
                        **({"pii_allowed": sorted(allowed)} if pii else {})} for call in calls]
            checkpoint("model", step_info, finished=not calls)
            if not pending:
                return [*([system] if system else []), *messages]
        while pending:
            if cancelled.is_set():
                raise InterruptedError()
            current = pending[0]
            call, step = current["call"], current["step"]
            name = call["function"]["name"]
            if not current["started"] and count >= limit:
                raise Paused(f"Использовано {count} вызовов инструментов. Можно продолжить с сохранённого шага.")
            raw = call["function"]["arguments"]
            try:
                args = json.loads(raw or "{}")
                if not isinstance(args, dict):
                    raise ValueError("Аргументы должны быть объектом JSON.")
                visible_args = prepare_arguments(name, args, set(current.get("pii_allowed", ()))) if prepare_arguments else args
            except ValueError as error:
                args = {"error": str(error)}
                visible_args = args
                failed = True
            else:
                failed = False
            signature, execution_key = call_keys(name, args)
            previous = failed_calls.get(execution_key) or failed_calls.get(signature)
            error = None
            if current["started"] and name not in resume_tools:
                result = {"error": "Вызов начат до прерывания, результат неизвестен. Проверь состояние перед повтором."}
                if name == "rlm_execute":
                    result.update(error_kind="interrupted", execution_unknown=True)
                failed = True
            else:
                if not current["started"]:
                    count += 1
                    current["started"] = True
                    payload = {"id": step, "provider_id": call["id"], "name": name, "args": visible_args}
                    if failed:
                        payload["invalid_arguments"] = raw
                    checkpoint("tool", payload)
                    emit("tool", payload)
                prepare(step, name)
                try:
                    if failed:
                        raise ValueError(args["error"])
                    if previous:
                        result = {"error": "Этот вызов уже завершился ошибкой с теми же аргументами.",
                                  "error_kind": "repeated_failure",
                                  "hint": "Исправь параметры по предыдущей ошибке, проверь нужное состояние "
                                          "отдельным чтением или используй другой источник."}
                        if previous.get("execution_unknown"):
                            result["execution_unknown"] = True
                            result["error"] = "Этот код уже был отправлен, его результат неизвестен."
                    else:
                        result = execute(name, visible_args)
                except (ValueError, OSError, HTTPException, KeyError, TypeError) as exc:
                    error = exc
                    result = exc.result if isinstance(exc, MCPToolError) else {"error": str(exc)}
                    failed = True
            shown = result.display if isinstance(result, ToolPresentation) else None
            result = result.message if isinstance(result, ToolPresentation) else result
            failed = failed or (isinstance(result, dict) and (bool(result.get("error")) or
                                 result.get("success") is False or result.get("execution_unknown") is True))
            tool_results.record(name, call["id"], result, failed)
            feedback = result
            if failed and isinstance(result, dict) and not previous:
                feedback, remember = tool_feedback(name, result, error)
                if remember:
                    unknown = feedback.get("execution_unknown") is True
                    key = execution_key if unknown and execution_key else signature
                    failed_calls[key] = {"tool": name, "execution_unknown": unknown}
            elif not failed and name in {"rlm_start", "rlm_execute", "rlm_end"}:
                # Successful execution or a new session can change the Python state.
                failed_calls = {key: entry for key, entry in failed_calls.items()
                                if entry["tool"] != "rlm_execute" or entry.get("execution_unknown")}
            tags = set()
            model_feedback = pii.data(feedback, tags) if pii else feedback
            model_result = preview_result(name, model_feedback, question)
            output = json.dumps(model_result, ensure_ascii=False)
            display = shown if shown is not None else result
            full = display
            if shown is None and (model_result != model_feedback or feedback != result):
                display = preview_result(name, feedback, question)
            preview = json.dumps(display, ensure_ascii=False)
            if shown is None and len(preview) > 14500:
                display = {"truncated": True, "excerpt": preview[:14000]}
            pending.pop(0)
            message = {"role": "tool", "tool_call_id": call["id"], "content": output}
            messages.append(pii.mark(message, tags) if pii else message)
            payload = {"id": step, "result": display, "error": failed}
            if display != full:
                payload["has_full_result"] = True
            journal_result = {**payload, "full_result": full}
            if failed and model_result != full:
                journal_result["feedback"] = model_result
            checkpoint("result", journal_result)
            emit("result", payload)
            if (name == "rlm_execute" and failed and isinstance(result, dict) and not feedback.get("execution_unknown")
                    and execution_limit_exceeded(result.get("error"))):
                raise Paused("Исчерпан лимит сеанса RLM. Продолжение откроет новый сеанс индекса.")


def verify_model(profile, cancelled):
    from .pii_payload import PiiPayload
    from .pii_vault import Vault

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
                 tools, execute, lambda *_: None, cancelled, pii=PiiPayload(Vault()))
    if not used or value not in output[-1]["content"]:
        raise ValueError("Модель не использовала контрольный результат инструмента.")
