"""Trace and live view of Harbor trials that run on ComputeSDK.

``computesdk.harbor`` writes one trace per trial under ``<trial>/computesdk/``:

- ``events.jsonl``: every sandbox create and destroy, command, transfer and resource sample.
- ``live/<session>/``: agent and grader files copied out of the sandbox while they grow.

Follow a running job, and stop it before it spends more than a budget::

    python -m computesdk.harbor_watch jobs/<job> --budget 5 --stop-pid <harbor pid>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TRACE_DIR = "computesdk"
EVENTS_FILE = "events.jsonl"
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
_MIN_SECRET_CHARS = 8
_TEXT_LIMIT_CHARS = 4000
# Stop below the budget: requests in flight still add cost.
_BUDGET_STOP_FRACTION = 0.9


class EventLog:
    """Appends one sandbox session's events to the trial's trace, without secret values."""

    def __init__(self, trial_dir: Path, session_id: str) -> None:
        self.directory = trial_dir / TRACE_DIR
        self.session_id = session_id
        self._secrets: list[str] = []
        self._next_id = 0
        self.hide_secrets(os.environ)

    def hide_secrets(self, env: Mapping[str, str], *, min_chars: int = _MIN_SECRET_CHARS) -> None:
        values = {value for name, value in env.items() if _SECRET_NAME.search(name) and len(value) >= min_chars}
        escaped = {json.dumps(value)[1:-1] for value in values}
        # Longest first, so a secret that contains another one is replaced whole.
        self._secrets = sorted({*self._secrets, *values, *escaped}, key=lambda secret: (-len(secret), secret))

    def redact_stream(self, data: bytes) -> tuple[bytes, bytes]:
        """Redact a chunk of a longer stream. Returns it and the end that may be a secret's start."""
        secrets = [secret.encode() for secret in self._secrets]
        for secret in secrets:
            data = data.replace(secret, b"[secret]")
        longest = max((len(secret) for secret in secrets), default=1)
        for size in range(min(longest - 1, len(data)), 0, -1):
            if any(secret.startswith(data[-size:]) for secret in secrets):
                return data[:-size], data[-size:]
        return data, b""

    def _clean(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {self._clean(key): self._clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._clean(item) for item in value]
        if not isinstance(value, str):
            return value
        for secret in self._secrets:
            value = value.replace(secret, "[secret]")
        half = _TEXT_LIMIT_CHARS // 2
        return value if len(value) <= _TEXT_LIMIT_CHARS else f"{value[:half]}\n[...]\n{value[-half:]}"

    def event(self, type_: str, **fields: Any) -> None:
        record = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "session": self.session_id,
            "event": type_,
            **{name: self._clean(value) for name, value in fields.items() if value is not None},
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / EVENTS_FILE).open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")

    @contextmanager
    def span(self, name: str, **fields: Any) -> Iterator[dict[str, Any]]:
        """Log ``<name>_start`` and ``<name>_end``; the caller adds results to the yielded dict."""
        self._next_id += 1
        span_id = self._next_id
        self.event(f"{name}_start", id=span_id, **fields)
        started = time.monotonic()
        result: dict[str, Any] = {}
        try:
            yield result
        except BaseException as error:
            result["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            self.event(f"{name}_end", id=span_id, seconds=round(time.monotonic() - started, 3), **result)


@dataclass
class TrialView:
    name: str
    stage: str = "queued"
    provider: str = ""
    sandboxes: dict[str, bool] = field(default_factory=dict)
    sandbox_usd: float = 0.0
    tokens: dict[str, int] = field(default_factory=dict)
    model_usd: float = 0.0
    reward: str = ""


def _json_lines(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:  # the last line can be half written
            continue
        if isinstance(record, dict):
            yield record


def read_trial(trial_dir: Path, prices: Mapping[str, float], now: float | None = None) -> TrialView:
    """Summarize a trial from its trace. Costs are estimates until the sandbox is destroyed."""
    now = time.time() if now is None else now
    view = TrialView(trial_dir.name)
    costs: dict[str, float] = {}
    rates: dict[str, tuple[float, float]] = {}
    for event in _json_lines(trial_dir / TRACE_DIR / EVENTS_FILE):
        kind = event["event"]
        role = "verifier" if "__verifier__" in event["session"] else "agent"
        sandbox_id = str(event.get("sandbox_id"))
        if kind == "create_start":
            view.stage = f"{role}: creating sandbox"
        elif kind == "sandbox_created":
            view.provider = event.get("provider", "")
            view.sandboxes[sandbox_id] = False
            created, rate = _timestamp(event), event.get("usd_per_second") or 0
            rates[sandbox_id] = created, rate
            costs[sandbox_id] = (now - created) * rate
        elif kind == "create_unresolved":
            view.sandboxes[sandbox_id] = False
        elif kind == "sandbox_destroyed":
            confirmed = view.sandboxes[sandbox_id] = event.get("confirmed", False)
            if confirmed:  # otherwise it may still be billing
                created, rate = rates.get(sandbox_id, (0.0, 0.0))
                costs[sandbox_id] = event.get("cost_usd", (_timestamp(event) - created) * rate)
            view.stage = f"{role}: sandbox destroyed"
        elif kind == "exec_start":
            view.stage = f"{role}: {' '.join(event['command'].split())[:60]}"
    view.sandbox_usd = sum(costs.values())

    # Codex reports running totals in each session file.
    for session in (trial_dir / TRACE_DIR / "live").rglob("rollout-*.jsonl"):
        usage: dict[str, int] = {}
        for record in _json_lines(session):
            payload = record.get("payload") or {}
            if payload.get("type") == "token_count" and payload.get("info"):
                usage = payload["info"].get("total_token_usage") or usage
        for name in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens"):
            view.tokens[name] = view.tokens.get(name, 0) + (usage.get(name) or 0)
    view.model_usd = token_cost(view.tokens, prices)

    result = _json_document(trial_dir / "result.json")
    if result.get("finished_at"):
        view.stage = "failed" if result.get("exception_info") else "done"
        view.model_usd = (result.get("agent_result") or {}).get("cost_usd") or view.model_usd
        rewards = (result.get("verifier_result") or {}).get("rewards") or {}
        view.reward = ", ".join(f"{name}={value}" for name, value in rewards.items())
    return view


def _timestamp(event: Mapping[str, Any]) -> float:
    return datetime.fromisoformat(event["time"]).timestamp()


def _json_document(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing or half written
        return {}
    return document if isinstance(document, dict) else {}


def token_cost(tokens: Mapping[str, int], prices: Mapping[str, float]) -> float:
    """Cost at ``prices`` in USD per million tokens. Input counts include cached and cache-write tokens."""
    cached = tokens.get("cached_input_tokens", 0)
    written = tokens.get("cache_write_input_tokens", 0)
    fresh = max(0, tokens.get("input_tokens", 0) - cached - written)
    parts = (
        ("input", fresh), ("cached", cached), ("cache_write", written), ("output", tokens.get("output_tokens", 0)),
    )  # fmt: skip
    return sum(count * prices.get(name, 0.0) for name, count in parts) / 1e6


def render(views: list[TrialView]) -> str:
    lines = []
    for view in views:
        lines.append(f"{view.name}  [{view.stage}]  {view.reward}".rstrip())
        for sandbox_id, destroyed in view.sandboxes.items():
            lines.append(f"    {view.provider} {sandbox_id}  {'destroyed' if destroyed else 'RUNNING'}")
        tokens = " ".join(f"{name.removesuffix('_tokens')}={count:,}" for name, count in view.tokens.items())
        lines.append(f"    sandbox ${view.sandbox_usd:.4f}  model ${view.model_usd:.4f}  {tokens}".rstrip())
    open_count = sum(not destroyed for view in views for destroyed in view.sandboxes.values())
    lines.append(f"TOTAL ${total_usd(views):.4f}  sandboxes not destroyed: {open_count}")
    return "\n".join(lines)


def total_usd(views: list[TrialView]) -> float:
    return sum(view.sandbox_usd + view.model_usd for view in views)


def _parse_prices(text: str) -> dict[str, float]:
    return {name.strip(): float(value) for name, _, value in (item.partition("=") for item in text.split(","))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m computesdk.harbor_watch", description=__doc__)
    parser.add_argument("job_dir", type=Path)
    parser.add_argument("--interval", type=float, default=10, help="seconds between refreshes")
    parser.add_argument("--once", action="store_true", help="print one summary and exit")
    parser.add_argument(
        "--prices",
        type=_parse_prices,
        default="input=0.10,cached=0.01,cache_write=0.125,output=0.50",
        help="USD per million tokens; the default is gpt-6-luna",
    )
    parser.add_argument("--budget", type=float, help="USD limit for the whole job, sandboxes plus model")
    parser.add_argument("--stop-pid", type=int, help="harbor process to interrupt when spend nears the budget")
    args = parser.parse_args(argv)
    while True:
        trials = sorted(path.parent for path in args.job_dir.glob("*/config.json"))
        views = [read_trial(trial, args.prices) for trial in trials]
        print(f"\n{datetime.now().isoformat(timespec='seconds')}\n{render(views)}", flush=True)
        if args.budget is not None and total_usd(views) >= args.budget * _BUDGET_STOP_FRACTION:
            print(f"Spend is near the ${args.budget:.2f} budget; stopping the job.", flush=True)
            if args.stop_pid:
                with suppress(ProcessLookupError):
                    os.kill(args.stop_pid, signal.SIGINT)
            return 3
        job = _json_document(args.job_dir / "result.json")
        if args.once or job.get("finished_at"):
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
