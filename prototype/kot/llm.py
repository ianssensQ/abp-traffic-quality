"""LLM-адаптер. Режимы: claude (Anthropic API) и stub (заглушка без ключа, детерминированная).

Правила (ТЗ §8.1): вызов LLM — отдельный узел графа; ответ — только по JSON-схеме;
неверный JSON — один повтор, затем режим «только цифры» (FT-26, S16). LLM не считает деньги:
все числа приходят из кода и проверяются после генерации.
"""
from __future__ import annotations

import json
import os
import time
from typing import Callable, Type

from pydantic import BaseModel, ValidationError

from . import db

MODEL = "claude-opus-5-5"


def mode() -> str:
    m = db.setting("llm_mode", "auto")
    if m == "stub":
        return "stub"
    return "claude" if os.environ.get("ANTHROPIC_API_KEY") else "stub"


def _strict(schema: dict) -> dict:
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            schema["additionalProperties"] = False
            schema["required"] = list(schema.get("properties", {}).keys())
        for v in list(schema.values()):
            _strict(v)
    elif isinstance(schema, list):
        for v in schema:
            _strict(v)
    return schema


def _claude(system: str, user: str, schema: Type[BaseModel], effort: str) -> tuple[str, str]:
    import anthropic
    client = anthropic.Anthropic(timeout=120.0, max_retries=1)
    r = client.messages.create(
        model=MODEL, max_tokens=16000, system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": _strict(schema.model_json_schema())}},
    )
    if r.stop_reason == "refusal":
        return "", "refusal"
    if r.stop_reason == "max_tokens":
        raise ValueError("ответ обрезан по max_tokens")
    return next(b.text for b in r.content if b.type == "text"), r.stop_reason


def call(run_id: str, node: str, system: str, user: str, schema: Type[BaseModel], stub: Callable[[], dict],
         effort: str = "medium") -> tuple[BaseModel, dict]:
    """Вернуть (объект по схеме, мета). Никогда не бросает исключение: при сбое — ответ «только цифры»."""
    m = mode()
    fault = db.setting("fault_llm", False)
    t0 = time.time()
    note, attempts = "", 0
    for attempt in range(2):
        attempts += 1
        try:
            if fault:
                raw = '{"broken": tru'  # S16: имитация неверного JSON
            elif m == "claude":
                raw, stop = _claude(system, user, schema, effort)
                if stop == "refusal":
                    note = "модель отказалась отвечать"
                    break
            else:
                raw = json.dumps(stub(), ensure_ascii=False)
            obj = schema.model_validate_json(raw)
            meta = {"mode": m, "attempts": attempts, "fallback": False}
            trace(run_id, node, "llm", {"system": system[:400], "user": user[:1500]}, obj.model_dump(),
                  int((time.time() - t0) * 1000), f"{m}, effort={effort}, попыток: {attempts}")
            return obj, meta
        except (ValidationError, ValueError) as e:
            note = f"неверный JSON: {str(e)[:120]}"
        except Exception as e:  # сеть, тайм-аут, лимиты
            note = f"ошибка вызова: {type(e).__name__}: {str(e)[:120]}"
    obj = schema.model_validate(stub())
    trace(run_id, node, "llm", {"user": user[:800]}, obj.model_dump(), int((time.time() - t0) * 1000),
          f"СБОЙ LLM ({note}). Режим «только цифры»: текст собран шаблоном из данных кода")
    return obj, {"mode": "numbers_only", "attempts": attempts, "fallback": True, "error": note}


def trace(run_id: str, node: str, kind: str, inp, out, ms: int = 0, note: str = ""):
    row = (run_id, node, kind, json.dumps(inp, ensure_ascii=False, default=str),
           json.dumps(out, ensure_ascii=False, default=str), ms, note, db.now().strftime(db.TS))
    with db.kot() as con:
        con.execute("INSERT INTO agent_step(run_id, node, kind, input, output, ms, note, ts) VALUES (?,?,?,?,?,?,?,?)", row)
