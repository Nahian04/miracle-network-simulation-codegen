from __future__ import annotations

import copy
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request


LLM_REPRODUCIBILITY_CONFIG_ENV = "MIRACLE_LLM_REPRODUCIBILITY_CONFIG"
LLM_CALL_LOG_ENV = "MIRACLE_LLM_CALL_LOG"

DEFAULT_LLM_REPRO_CONFIG_PATH = Path(__file__).resolve().parents[1] / "configs" / "llm_reproducibility.json"
BASE_LLM_REPRO_CONFIG: dict[str, Any] = {
    "common": {
        "temperature": None,
        "top_p": None,
        "max_tokens": None,
        "seed": None,
        "allow_fallbacks": False,
        "generation_attempts": 1,
        "transport_retries": 3,
    },
    "models": {},
    "strict_reproducibility_mode": True,
    "save_llm_request_settings_log": True,
    "pricing": {},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _normalized_config_path(config_path: str | Path | None) -> Path | None:
    explicit = str(config_path or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_value = os.getenv(LLM_REPRODUCIBILITY_CONFIG_ENV, "").strip()
    if env_value:
        return Path(env_value).expanduser().resolve()
    if DEFAULT_LLM_REPRO_CONFIG_PATH.exists():
        return DEFAULT_LLM_REPRO_CONFIG_PATH
    return None


def export_llm_reproducibility_config_env(config_path: str | Path | None) -> Path | None:
    resolved = _normalized_config_path(config_path)
    if resolved is None:
        return None
    os.environ[LLM_REPRODUCIBILITY_CONFIG_ENV] = str(resolved)
    return resolved


def export_llm_call_log_env(log_path: str | Path | None) -> Path | None:
    cleaned = str(log_path or "").strip()
    if not cleaned:
        return None
    resolved = Path(cleaned).expanduser().resolve()
    os.environ[LLM_CALL_LOG_ENV] = str(resolved)
    return resolved


def load_llm_reproducibility_config(config_path: str | Path | None = None) -> tuple[dict[str, Any], str]:
    resolved = _normalized_config_path(config_path)
    config = copy.deepcopy(BASE_LLM_REPRO_CONFIG)
    if resolved is None:
        return config, "default"
    if not resolved.exists():
        raise FileNotFoundError(f"LLM reproducibility config does not exist: {resolved}")
    override = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(override, dict):
        raise ValueError(f"LLM reproducibility config must be a JSON object: {resolved}")
    return _deep_merge(config, override), str(resolved)


def infer_backend_from_base_url(base_url: str) -> str:
    lowered = str(base_url).strip().lower()
    if "openrouter.ai" in lowered:
        return "openrouter"
    return "local_openai_compatible"


def _looks_like_seed_key(key: str) -> bool:
    normalized = str(key).strip().lower()
    return normalized == "seed" or normalized.endswith("_seed")


def _stage_section(config: dict[str, Any], stage: str | None) -> dict[str, Any]:
    stage_name = str(stage or "").strip()
    if not stage_name:
        return {}
    stages = config.get("stages", {})
    if not isinstance(stages, dict):
        return {}
    stage_config = stages.get(stage_name, {})
    return dict(stage_config) if isinstance(stage_config, dict) else {}


def resolve_llm_reproducibility_settings(
    *,
    model: str,
    base_url: str,
    stage: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    config, config_source = load_llm_reproducibility_config(config_path)
    stage_config = _stage_section(config, stage)
    common = _deep_merge(dict(config.get("common", {})), dict(stage_config.get("common", {})))
    model_configs = dict(config.get("models", {}))
    model_config = dict(model_configs.get(model, {}))
    stage_models = stage_config.get("models", {})
    if isinstance(stage_models, dict) and isinstance(stage_models.get(model), dict):
        model_config = _deep_merge(model_config, dict(stage_models.get(model, {})))

    strict = bool(stage_config.get("strict_reproducibility_mode", config.get("strict_reproducibility_mode", False)))
    backend = str(model_config.get("backend", "")).strip() or infer_backend_from_base_url(base_url)
    provider_order = model_config.get("provider_order")
    seed_field_name = str(model_config.get("seed_field_name", "")).strip() or None
    disable_common_seed = bool(model_config.get("disable_common_seed", False))
    payload_overrides = dict(model_config.get("payload", {}))
    common_seed = common.get("seed")
    explicit_seed_keys = [key for key in payload_overrides if _looks_like_seed_key(key)]
    if common_seed is not None and not explicit_seed_keys and not disable_common_seed:
        if seed_field_name:
            payload_overrides[seed_field_name] = common_seed
        elif strict:
            raise RuntimeError(
                f"Model {model!r} requested common seed={common_seed}, but no seed_field_name is configured."
            )

    generation_attempts = int(common.get("generation_attempts", 1))
    transport_retries = int(common.get("transport_retries", 1))
    if generation_attempts != 1 and strict:
        raise RuntimeError(
            "This pipeline supports exactly one semantic generation attempt per stage. "
            f"Requested generation_attempts={generation_attempts}."
        )

    request_settings: dict[str, Any] = {}
    for key in ("temperature", "top_p", "max_tokens"):
        value = common.get(key)
        if value is not None:
            request_settings[key] = value

    if backend == "openrouter":
        provider_settings: dict[str, Any] = {}
        if provider_order is not None:
            provider_settings["order"] = provider_order
        allow_fallbacks = common.get("allow_fallbacks")
        if allow_fallbacks is not None:
            provider_settings["allow_fallbacks"] = allow_fallbacks
        if provider_settings:
            request_settings["provider"] = provider_settings
    elif provider_order is not None and strict:
        raise RuntimeError(
            f"Model {model!r} uses backend {backend!r}, which does not support provider_order routing controls."
        )

    for key, value in payload_overrides.items():
        if value is not None:
            request_settings[key] = value

    return {
        "model": model,
        "backend": backend,
        "base_url": base_url,
        "config_source": config_source,
        "transport_retries": max(1, transport_retries),
        "generation_attempts": max(1, generation_attempts),
        "strict_reproducibility_mode": strict,
        "save_llm_request_settings_log": bool(
            stage_config.get("save_llm_request_settings_log", config.get("save_llm_request_settings_log", False))
        ),
        "provider_order": provider_order,
        "request_settings": request_settings,
        "model_config_found": model in model_configs,
        "stage": str(stage or "").strip(),
    }


def default_transport_retries(config_path: str | Path | None = None, stage: str | None = None) -> int:
    config, _ = load_llm_reproducibility_config(config_path)
    common = _deep_merge(dict(config.get("common", {})), dict(_stage_section(config, stage).get("common", {})))
    value = int(common.get("transport_retries", 1))
    return max(1, value)


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _usage_value(usage: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = _safe_int(usage.get(key))
        if value is not None:
            return value
    return None


def extract_llm_usage(response_payload: dict[str, Any] | None) -> dict[str, int | None]:
    if not isinstance(response_payload, dict):
        return {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    usage = response_payload.get("usage", {})
    if not isinstance(usage, dict):
        usage = {}
    prompt_tokens = _usage_value(usage, ("prompt_tokens", "input_tokens", "prompt_eval_count"))
    completion_tokens = _usage_value(usage, ("completion_tokens", "output_tokens", "eval_count"))
    total_tokens = _usage_value(usage, ("total_tokens",))
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


def response_content_char_count(response_payload: dict[str, Any] | None) -> int:
    if not isinstance(response_payload, dict):
        return 0
    total = 0
    choices = response_payload.get("choices", [])
    if not isinstance(choices, list):
        return 0
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message", {})
        content = message.get("content", "") if isinstance(message, dict) else ""
        if isinstance(content, str):
            total += len(content)
    return total


def request_message_char_count(payload: dict[str, Any]) -> int:
    messages = payload.get("messages", [])
    if not isinstance(messages, list):
        return 0
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            total += len(content)
    return total


def request_message_count(payload: dict[str, Any]) -> int:
    messages = payload.get("messages", [])
    return len(messages) if isinstance(messages, list) else 0


def resolve_model_pricing(model: str, config_path: str | Path | None = None) -> dict[str, float | None]:
    config, _ = load_llm_reproducibility_config(config_path)
    model_config = {}
    models = config.get("models", {})
    if isinstance(models, dict) and isinstance(models.get(model), dict):
        model_config = dict(models[model])

    pricing = {}
    global_pricing = config.get("pricing", {})
    if isinstance(global_pricing, dict) and isinstance(global_pricing.get(model), dict):
        pricing = dict(global_pricing[model])
    if isinstance(model_config.get("pricing"), dict):
        pricing = _deep_merge(pricing, dict(model_config["pricing"]))

    input_rate = _safe_float(
        pricing.get("input_per_million_tokens", pricing.get("prompt_per_million_tokens"))
    )
    output_rate = _safe_float(
        pricing.get("output_per_million_tokens", pricing.get("completion_per_million_tokens"))
    )
    return {
        "input_per_million_tokens": input_rate,
        "output_per_million_tokens": output_rate,
    }


def estimate_llm_cost_usd(
    *,
    model: str,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    config_path: str | Path | None = None,
) -> float | None:
    pricing = resolve_model_pricing(model, config_path)
    input_rate = pricing["input_per_million_tokens"]
    output_rate = pricing["output_per_million_tokens"]
    if input_rate is None or output_rate is None or prompt_tokens is None or completion_tokens is None:
        return None
    return (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000.0


def append_llm_call_log(
    *,
    log_path: str | Path | None,
    record: dict[str, Any],
) -> None:
    cleaned = str(log_path or os.getenv(LLM_CALL_LOG_ENV, "")).strip()
    if not cleaned:
        return
    path = Path(cleaned).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def request_chat_completion(
    *,
    client: dict[str, str],
    payload: dict[str, Any],
    stage: str,
    model: str,
    timeout: int,
    llm_call_log: str | Path | None = None,
    llm_reproducibility_config: str | Path | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    started_perf = time.perf_counter()
    response_payload: dict[str, Any] | None = None
    error_message = ""
    error_type = ""
    http_status: int | None = None
    caught_exc: Exception | None = None
    request = urllib_request.Request(
        url=f"{client['base_url']}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {client['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            http_status = getattr(response, "status", None)
            response_payload = json.loads(response.read().decode("utf-8"))
    except urllib_error.HTTPError as exc:
        caught_exc = exc
        error_type = "HTTPError"
        http_status = exc.code
        details = exc.read().decode("utf-8", errors="ignore")
        error_message = f"LLM backend HTTP error {exc.code}: {details}"
    except urllib_error.URLError as exc:
        caught_exc = exc
        error_type = "URLError"
        error_message = f"LLM backend request failed: {exc}"
    except Exception as exc:
        caught_exc = exc
        error_type = exc.__class__.__name__
        error_message = f"LLM backend response handling failed: {exc}"
    finally:
        latency_sec = time.perf_counter() - started_perf
        usage = extract_llm_usage(response_payload)
        prompt_tokens = usage["prompt_tokens"]
        completion_tokens = usage["completion_tokens"]
        estimated_cost = estimate_llm_cost_usd(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            config_path=llm_reproducibility_config,
        )
        record = {
            "logged_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "started_at_utc": started_at,
            "call_id": str(uuid.uuid4()),
            "stage": stage,
            "model": model,
            "base_url": client.get("base_url", ""),
            "status": "error" if error_message else "ok",
            "http_status": http_status,
            "latency_sec": round(latency_sec, 6),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": usage["total_tokens"],
            "estimated_cost_usd": estimated_cost,
            "request_message_count": request_message_count(payload),
            "request_chars": request_message_char_count(payload),
            "response_chars": response_content_char_count(response_payload),
            "error_type": error_type,
            "error_message": error_message[:1000],
        }
        if metadata:
            record.update({f"meta_{key}": value for key, value in metadata.items()})
        append_llm_call_log(log_path=llm_call_log, record=record)

    if caught_exc is not None:
        raise RuntimeError(error_message) from caught_exc
    if response_payload is None:
        raise RuntimeError("LLM backend returned no response payload")
    return response_payload


def apply_llm_reproducibility_settings_to_payload(
    *,
    payload: dict[str, Any],
    model: str,
    base_url: str,
    stage: str | None = None,
    config_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved = resolve_llm_reproducibility_settings(
        model=model,
        base_url=base_url,
        stage=stage,
        config_path=config_path,
    )
    settings = dict(resolved["request_settings"])
    final_payload = copy.deepcopy(payload)

    provider_settings = settings.pop("provider", None)
    if provider_settings:
        existing_provider = dict(final_payload.get("provider", {}))
        existing_provider.update(provider_settings)
        final_payload["provider"] = existing_provider

    for key, value in settings.items():
        final_payload[key] = value
    return final_payload, resolved


def maybe_write_llm_request_settings_log(
    *,
    log_path: str | Path | None,
    resolved_settings: dict[str, Any],
    stage: str,
) -> None:
    if not resolved_settings.get("save_llm_request_settings_log"):
        return
    cleaned = str(log_path or "").strip()
    if not cleaned:
        return
    path = Path(cleaned).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "stage": stage,
        "model": resolved_settings.get("model"),
        "resolved_stage": resolved_settings.get("stage"),
        "backend": resolved_settings.get("backend"),
        "base_url": resolved_settings.get("base_url"),
        "provider_order": resolved_settings.get("provider_order"),
        "request_settings": resolved_settings.get("request_settings", {}),
        "transport_retries": resolved_settings.get("transport_retries"),
        "generation_attempts": resolved_settings.get("generation_attempts"),
        "strict_reproducibility_mode": resolved_settings.get("strict_reproducibility_mode"),
        "config_source": resolved_settings.get("config_source"),
        "model_config_found": resolved_settings.get("model_config_found"),
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_effective_llm_reproducibility_config(
    *,
    output_path: str | Path | None,
    config_path: str | Path | None = None,
) -> Path | None:
    cleaned = str(output_path or "").strip()
    if not cleaned:
        return None
    path = Path(cleaned).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    config, config_source = load_llm_reproducibility_config(config_path)
    payload = {
        "config_source": config_source,
        "config": config,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


