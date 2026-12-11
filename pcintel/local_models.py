"""Installation metadata, not a model engine. No automatic weight download."""

import os
from pathlib import Path

from pcintel.llm import OllamaProvider, ProviderError

# Upper end of currently published variants; actual transfer is shown by Ollama.
# RAM guidance includes working space at a short context, not a hardware guarantee.
LOCAL_MODELS = (
    ("qwen3.5:2b", 3_100_000_000, 6),
    ("qwen3.5:4b", 4_000_000_000, 8),
    ("qwen3.5:9b", 7_600_000_000, 16),
)


def print_local_info():
    total = available = 0
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        fields = {line.split(":")[0]: int(line.split()[1]) * 1024
                  for line in meminfo.read_text().splitlines() if line.startswith(("MemTotal:", "MemAvailable:"))}
        total, available = fields.get("MemTotal", 0), fields.get("MemAvailable", 0)
    # cgroup memory.max is the effective Docker limit, if configured.
    try:
        limit = int(Path("/sys/fs/cgroup/memory.max").read_text().strip())
        total = min(total, limit) if total else limit
        used = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        available = min(available, max(0, limit - used))
    except (OSError, ValueError):
        pass
    print(f"MEMORY|{total}|{available}|{os.cpu_count() or 1}")
    for name, size, ram in LOCAL_MODELS:
        print(f"MODEL|{name}|{size}|{ram}|Apache-2.0")


def pull_selected(provider, *, consent: bool):
    if not consent or not isinstance(provider, OllamaProvider):
        raise ProviderError("consent_required")
    if provider.config.model not in {item[0] for item in LOCAL_MODELS}:
        raise ProviderError("configuration")
    print("Загрузка выбранной модели подтверждена. Веса сохранятся в томе Ollama.", flush=True)
    provider.pull_model(consent=True)
    print("Модель загружена. Установочная сеть должна быть закрыта перед запуском бота.", flush=True)
