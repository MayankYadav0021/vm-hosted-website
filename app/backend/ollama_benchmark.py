
import json
import time
import uuid
import urllib.request
import urllib.error
import statistics
import threading
from datetime import datetime, timezone
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]

# Preserve historical experiments separately.
LEGACY_RESULTS_FILE = ROOT / "results" / "ollama_benchmarks.json"
LAPTOP_RESULTS_FILE = ROOT / "results" / "ollama_laptop" / "ollama_benchmarks.json"

OLLAMA_URL = "http://127.0.0.1:11434"


def api_request(endpoint, payload=None, timeout=600):
    data = None
    headers = {}

    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        f"{OLLAMA_URL}{endpoint}",
        data=data,
        headers=headers,
        method="POST" if data else "GET",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Ollama request failed: {exc}") from exc


def available_models():
    data = api_request("/api/tags", timeout=10)
    models = []

    for item in data.get("models", []):
        capabilities = item.get("capabilities", [])
        families = item.get("details", {}).get("families", [])

        if "embedding" in capabilities or "embedding" in families:
            continue

        models.append(item["name"])

    return models

def system_memory_gb():
    return round(psutil.virtual_memory().used / (1024 ** 3), 3)


def ollama_process_memory_gb():
    """Sample RSS of Ollama processes; this is process RSS, not model-only RAM."""
    total = 0

    for process in psutil.process_iter(["name", "cmdline", "memory_info"]):
        try:
            name = (process.info.get("name") or "").lower()
            cmdline = " ".join(process.info.get("cmdline") or []).lower()

            if "ollama" in name or "ollama" in cmdline:
                memory = process.info.get("memory_info")
                if memory:
                    total += memory.rss

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    return total / (1024 ** 3)


class MemorySampler:
    def __init__(self, interval=0.1):
        self.interval = interval
        self.peak_process_gb = 0.0
        self.peak_system_gb = 0.0
        self.running = False
        self.thread = None

    def sample(self):
        while self.running:
            self.peak_process_gb = max(
                self.peak_process_gb,
                ollama_process_memory_gb()
            )
            self.peak_system_gb = max(
                self.peak_system_gb,
                system_memory_gb()
            )
            time.sleep(self.interval)

    def start(self):
        self.running = True
        self.peak_process_gb = ollama_process_memory_gb()
        self.peak_system_gb = system_memory_gb()
        self.thread = threading.Thread(target=self.sample, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)


def generate(model, prompt, max_tokens):
    return api_request(
        "/api/generate",
        {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "num_predict": max_tokens,
                "temperature": 0,
                "seed": 42,
            },
        },
    )


def read_history(path):
    if not path.exists():
        return []

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_job(job):
    LAPTOP_RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)

    history = read_history(LAPTOP_RESULTS_FILE)
    history.insert(0, job)

    LAPTOP_RESULTS_FILE.write_text(
        json.dumps(history, indent=2),
        encoding="utf-8",
    )


def run_benchmark(model, prompt, repeat=3, max_tokens=128):
    if model not in available_models():
        raise ValueError(f"Model '{model}' is not installed in Ollama.")

    if not prompt or not prompt.strip():
        raise ValueError("A benchmark prompt is required.")

    if repeat < 1 or repeat > 5:
        raise ValueError("Repetitions must be between 1 and 5.")

    if max_tokens < 16 or max_tokens > 1024:
        raise ValueError("Maximum tokens must be between 16 and 1024.")

    # Warm-up is deliberately excluded from measured trials.
    print(f"Warming up {model}...")
    warmup = generate(model, prompt, max_tokens)

    records = []

    for trial in range(1, repeat + 1):
        memory_before = system_memory_gb()
        process_memory_before = ollama_process_memory_gb()

        sampler = MemorySampler()
        sampler.start()

        started = time.perf_counter()

        try:
            result = generate(model, prompt, max_tokens)
        except Exception:
            sampler.stop()
            raise

        elapsed = time.perf_counter() - started
        sampler.stop()

        eval_count = int(result.get("eval_count") or 0)
        eval_duration_ns = int(result.get("eval_duration") or 0)
        prompt_eval_count = int(result.get("prompt_eval_count") or 0)
        prompt_eval_duration_ns = int(result.get("prompt_eval_duration") or 0)
        load_duration_ns = int(result.get("load_duration") or 0)

        generation_seconds = eval_duration_ns / 1e9
        prompt_seconds = prompt_eval_duration_ns / 1e9

        records.append({
            "trial": trial,
            "response": result.get("response", ""),
            "generated_tokens": eval_count,
            "prompt_tokens": prompt_eval_count,
            "total_time_seconds": round(elapsed, 4),
            "generation_time_seconds": round(generation_seconds, 4),
            "prompt_processing_seconds": round(prompt_seconds, 4),
            "tokens_per_second": round(
                eval_count / generation_seconds, 3
            ) if generation_seconds > 0 else 0,
            "model_load_time_seconds": round(load_duration_ns / 1e9, 4),
            "system_memory_before_gb": memory_before,
            "system_memory_after_gb": system_memory_gb(),
            "system_memory_delta_gb": round(
                system_memory_gb() - memory_before, 4
            ),
            "ollama_process_memory_before_gb": round(process_memory_before, 3),
            "ollama_process_peak_memory_gb": round(
                sampler.peak_process_gb, 3
            ),
            "system_peak_memory_gb": sampler.peak_system_gb,
            "cpu_percent_after": psutil.cpu_percent(interval=0.1),
            "ollama_total_duration_ns": int(
                result.get("total_duration") or 0
            ),
            "status": "completed",
        })

    speeds = [r["tokens_per_second"] for r in records]
    latencies = [r["total_time_seconds"] for r in records]
    generation_times = [r["generation_time_seconds"] for r in records]
    load_times = [r["model_load_time_seconds"] for r in records]

    def mean(values):
        return round(statistics.mean(values), 4) if values else 0

    def std(values):
        return round(statistics.stdev(values), 4) if len(values) > 1 else 0

    job = {
        "id": str(uuid.uuid4()),
        "type": "Ollama Laptop LLM Benchmark",
        "provider": "Ollama",
        "environment": "WSL2 Ubuntu 24.04 / CPU",
        "model": model,
        "prompt": prompt,
        "repetitions": repeat,
        "warmup_completed": True,
        "warmup_generated_tokens": int(warmup.get("eval_count") or 0),
        "max_tokens": max_tokens,
        "status": "completed",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "trials": records,
        "summary": {
            "average_tokens_per_second": mean(speeds),
            "std_tokens_per_second": std(speeds),
            "average_latency_seconds": mean(latencies),
            "std_latency_seconds": std(latencies),
            "average_generation_time_seconds": mean(generation_times),
            "average_model_load_time_seconds": mean(load_times),
            "average_ollama_process_peak_memory_gb": mean(
                [r["ollama_process_peak_memory_gb"] for r in records]
            ),
            "successful_trials": len(records),
        },
    }

    save_job(job)
    return job


def benchmark_history():
    # Merge new laptop experiments with historical records for the dashboard.
    laptop = read_history(LAPTOP_RESULTS_FILE)
    legacy = read_history(LEGACY_RESULTS_FILE)

    combined = laptop + legacy
    combined.sort(
        key=lambda item: item.get("created_at", ""),
        reverse=True,
    )
    return combined
