# -*- coding: utf-8 -*-
"""
updater.py
----------
Queries the Hugging Face API for popular GGUF model repositories,
parses parameters, estimates memory, and updates the models database.
"""

import json
import os
import re
import time
import urllib.request
from src import config

__all__ = ["update_models_catalog", "auto_update_catalog_if_stale"]


_JUNK_NAME = re.compile(
    r"uncensored|heretic|abliterat|imatrix|nsfw|merge|roleplay|deckard|"
    r"asr|tts|speech|audio|music|parakeet|whisper|voice|embed",
    re.I,
)


_TRUSTED_AUTHORS = {
    "unsloth", "bartowski", "lmstudio-community", "ggml-org", "qwen", "google", "meta-llama",
    "mistralai", "microsoft", "ibm-granite", "nvidia", "openai", "deepseek-ai", "zai-org",
    "thudm", "huggingfacetb", "allenai", "liquidai", "coherelabs", "tiiuae",
}


def _dedupe_key(name: str) -> str:
    """Normalise a model name so 'Qwen3.8 27b It GGUF' == 'Qwen3.8 27B'."""
    key = re.sub(r"[^a-z0-9]+", " ", name.lower())
    key = re.sub(r"\b(it|instruct|gguf|mtp|a\d+b)\b", " ", key)
    return re.sub(r"[^a-z0-9]+", "", key)


def _ollama_tag_exists(tag: str) -> bool:
    """Return True when *tag* exists in the official Ollama registry."""
    if not tag:
        return False
    model, _, version = tag.partition(":")
    url = f"https://registry.ollama.ai/v2/library/{model}/manifests/{version or 'latest'}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/vnd.docker.distribution.manifest.v2+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return resp.status == 200
    except Exception:
        return False


def _catalog_meta_path() -> str:
    return os.path.join(config.CURRENT_DIR, "data", "catalog_meta.json")


def _read_catalog_meta() -> dict:
    try:
        with open(_catalog_meta_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_catalog_meta(meta: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_catalog_meta_path()), exist_ok=True)
        with open(_catalog_meta_path(), "w", encoding="utf-8") as f:
            json.dump(meta, f)
    except Exception:
        pass


def auto_update_catalog_if_stale() -> dict:
    meta = _read_catalog_meta()
    last_update = meta.get("last_update", 0)
    hours_since = (time.time() - last_update) / 3600.0
    if hours_since < config.CATALOG_AUTO_UPDATE_HOURS:
        return {"success": True, "added": 0, "total": 0, "skipped": True}
    last_attempt = meta.get("last_attempt", 0)
    if (time.time() - last_attempt) / 3600.0 < 1:
        return {"success": True, "added": 0, "total": 0, "skipped": True}
    _write_catalog_meta({**meta, "last_attempt": time.time()})
    result = update_models_catalog()
    if result.get("success"):
        _write_catalog_meta({"last_update": time.time(), "last_attempt": time.time()})
    return result


def update_models_catalog() -> dict:
    """
    Query Hugging Face API for popular GGUF model repositories,
    parse parameters size, estimate RAM/VRAM requirements,
    and update data/models.json and data/models_online.json
    without deleting pre-existing entries.

    Returns a dict: {'success': bool, 'added': int, 'total': int, 'error': str}
    """
    url = "https://huggingface.co/api/models?filter=gguf&sort=downloads&direction=-1&limit=40"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        import ssl
        context = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=8, context=context) as resp:
            models_data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"success": False, "error": str(e), "added": 0, "total": 0}

    models_path = os.path.join(config.CURRENT_DIR, "data", "models.json")
    models_online_path = os.path.join(config.CURRENT_DIR, "data", "models_online.json")

    # Read current models
    try:
        with open(models_path, "r", encoding="utf-8") as f:
            existing_models = json.load(f)
    except Exception:
        existing_models = []

    # Map existing entries by lowercase name or ollama_tag or id
    existing_ids = {m["id"] for m in existing_models}
    existing_tags = {m.get("ollama_tag") for m in existing_models if m.get("ollama_tag")}
    existing_keys = {_dedupe_key(m.get("name", "")) for m in existing_models}

    added_count = 0

    for item in models_data:
        repo_id = item.get("id", "")
        if not repo_id:
            continue

        repo_parts = repo_id.split("/")
        author = repo_parts[0] if len(repo_parts) > 1 else "Hugging Face"
        name_raw = repo_parts[-1]

        if repo_id.split("/")[0].lower() not in _TRUSTED_AUTHORS:
            continue
        if _JUNK_NAME.search(repo_id) or _JUNK_NAME.search(item.get("pipeline_tag") or ""):
            continue

        cleaned_id = repo_id.replace("/", "_").replace("-", "_").lower()

        # Check tags for parameter size (e.g. 7b, 8b)
        params_match = re.search(r"([0-9.]+)\s*[bB]", name_raw)
        if not params_match:
            for tag in item.get("tags", []):
                m = re.match(r"^([0-9.]+)[bB]$", tag)
                if m:
                    params_match = m
                    break

        if not params_match:
            continue  # Skip if we cannot infer parameter size

        try:
            params_b = float(params_match.group(1))
        except ValueError:
            continue

        # Format clean name
        name_clean = name_raw.replace("-GGUF", "").replace("-gguf", "").replace("-", " ")
        name_clean = " ".join([w.capitalize() for w in name_clean.split()])

        # Guess Ollama tag
        ollama_tag = ""
        name_lower = name_clean.lower()
        param_str = params_match.group(1).lower() + "b"

        if "llama" in name_lower:
            v_num = "4" if "4" in name_lower else "3.1" if "3.1" in name_lower else "3"
            ollama_tag = f"llama{v_num}:{param_str}"
        elif "qwen" in name_lower:
            v_num = "2.5" if "2.5" in name_lower else "3" if "3" in name_lower else ""
            prefix = f"qwen{v_num}" if v_num else "qwen"
            if "coder" in name_lower:
                ollama_tag = f"{prefix}-coder:{param_str}"
            else:
                ollama_tag = f"{prefix}:{param_str}"
        elif "gemma" in name_lower:
            v_num = "2" if "2" in name_lower else "3" if "3" in name_lower else "4" if "4" in name_lower else ""
            prefix = f"gemma{v_num}" if v_num else "gemma"
            ollama_tag = f"{prefix}:{param_str}"
        elif "phi" in name_lower:
            v_num = "4" if "4" in name_lower else "3"
            if "mini" in name_lower:
                ollama_tag = f"phi{v_num}:mini"
            else:
                ollama_tag = f"phi{v_num}:{param_str}"
        elif "mistral" in name_lower:
            ollama_tag = "mistral"
        elif "glm" in name_lower:
            ollama_tag = f"glm4:{param_str}"
        elif "deepseek" in name_lower:
            if "r1" in name_lower:
                ollama_tag = f"deepseek-r1:{param_str}"
            elif "coder" in name_lower:
                ollama_tag = f"deepseek-coder-v2:{param_str}"

        # Only keep tags that really exist in the Ollama registry
        if ollama_tag and not _ollama_tag_exists(ollama_tag):
            ollama_tag = ""

        # Skip repackaged copies of models we already list
        if _dedupe_key(name_clean) in existing_keys:
            continue

        # Prevent duplicate entries by ID or Ollama tag
        if cleaned_id in existing_ids:
            continue
        if ollama_tag and ollama_tag in existing_tags:
            continue

        # Resource estimates for Q4 quantization
        vram_est = round(params_b * 0.6 + 0.5, 1)
        ram_est = round(params_b * 0.95 + 1.0, 1)

        category = "Text (LLM)"
        if item.get("pipeline_tag") in ["image-to-text", "text-to-image"]:
            category = "Image Generation"

        new_model = {
            "id": cleaned_id,
            "name": name_clean,
            "category": category,
            "params": f"{params_match.group(1)} Billion",
            "context": "8K ctx",
            "vram_q4": vram_est,
            "ram_q4": ram_est,
            "description": f"Modelo {name_clean} alojado en Hugging Face ({author}). Descubierto y analizado de forma automática.",
            "provider": f"{author} / HuggingFace"
        }

        if ollama_tag:
            new_model["ollama_tag"] = ollama_tag
            new_model["provider"] = f"{author} / Ollama"
        else:
            new_model["download_url"] = f"https://huggingface.co/{repo_id}"
            new_model["provider"] = f"{author} / HuggingFace"

        existing_models.append(new_model)
        existing_ids.add(cleaned_id)
        existing_keys.add(_dedupe_key(name_clean))
        if ollama_tag:
            existing_tags.add(ollama_tag)
        added_count += 1

    if added_count > 0:
        for path in [models_path, models_online_path]:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(existing_models, f, ensure_ascii=False, indent=2)
        from .models import clear_models_cache
        clear_models_cache()

    _write_catalog_meta({"last_update": time.time()})
    return {"success": True, "added": added_count, "total": len(existing_models)}
