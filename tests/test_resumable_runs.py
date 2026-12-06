import json
import threading
import time
from pathlib import Path

import pytest

import chilango_bench.cli as cli
from chilango_bench.cli import main
from chilango_bench.dataset.loader import load_dataset
from chilango_bench.dataset.models import BenchmarkItem, Category, EvaluationType
from chilango_bench.evaluators.base import EvaluationResult
from chilango_bench.evaluators.engine import EvaluationEngine
from chilango_bench.evaluators.metrics import aggregate_metrics
from chilango_bench.runners.base import BaseRunner, RunnerResponse
from chilango_bench.runners.cache import CachedRunner, CacheIdentity, ResponseCache
from chilango_bench.runners.factory import Provider
from chilango_bench.runners.mock import MockRunner

SEED = "datasets/v1/chilango-bench.jsonl"


def multiple_choice(count: int) -> list[BenchmarkItem]:
    items = [i for i in load_dataset(SEED) if i.eval_type is EvaluationType.MULTIPLE_CHOICE]
    return items[:count]


class GaugedRunner(BaseRunner):
    """Records how many calls overlap; with a barrier, fails unless `parties` calls overlap."""

    def __init__(self, parties: int | None = None) -> None:
        super().__init__("gauged")
        self.barrier = threading.Barrier(parties) if parties else None
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> RunnerResponse:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.barrier is not None:
                self.barrier.wait(timeout=5)
            else:
                time.sleep(0.01)
        finally:
            with self.lock:
                self.active -= 1
        return RunnerResponse(text="A", latency_seconds=0.1, model_name=self.model_name)


class InterruptingRunner(MockRunner):
    """Answers normally, then raises KeyboardInterrupt on call number `stop_at`, as Ctrl+C would."""

    def __init__(self, stop_at: int, model: str = "qwen2.5:1.5b") -> None:
        super().__init__(model)
        self.stop_at = stop_at

    def generate(
        self,
        prompt: str,
        system_prompt: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> RunnerResponse:
        if self.call_count + 1 == self.stop_at:
            self.call_count += 1
            raise KeyboardInterrupt
        return super().generate(prompt, system_prompt, temperature, max_tokens)


def test_concurrency_reaches_but_never_exceeds_the_limit() -> None:
    items = multiple_choice(9)
    runner = GaugedRunner(parties=3)

    results, _ = EvaluationEngine(runner).run_benchmark(items, concurrency=3)

    assert runner.peak == 3
    assert [r.item_id for r in results] == [i.id for i in items]


def test_the_default_runs_one_item_at_a_time() -> None:
    runner = GaugedRunner()

    EvaluationEngine(runner).run_benchmark(multiple_choice(6))

    assert runner.peak == 1


def test_progress_counts_every_item_once() -> None:
    seen: list[tuple[int, int]] = []

    EvaluationEngine(GaugedRunner()).run_benchmark(
        multiple_choice(5), lambda index, total, _: seen.append((index, total)), concurrency=2
    )

    assert sorted(seen) == [(i, 5) for i in range(1, 6)]


def test_concurrency_must_be_positive() -> None:
    with pytest.raises(ValueError, match="concurrency"):
        EvaluationEngine(MockRunner()).run_benchmark(multiple_choice(1), concurrency=0)


def test_an_interrupted_run_resumes_without_repeating_finished_calls(tmp_path: Path) -> None:
    items = multiple_choice(8)
    identity = CacheIdentity("ollama", "qwen2.5:1.5b")
    interrupted = InterruptingRunner(stop_at=4)

    with pytest.raises(KeyboardInterrupt):
        EvaluationEngine(
            CachedRunner(interrupted, ResponseCache(tmp_path), identity)
        ).run_benchmark(items)

    fresh = MockRunner("qwen2.5:1.5b")
    results, metrics = EvaluationEngine(
        CachedRunner(fresh, ResponseCache(tmp_path), identity)
    ).run_benchmark(items)

    finished_before = interrupted.call_count - 1
    assert 3 <= finished_before <= 4, "items not yet started must be cancelled"
    assert finished_before + fresh.call_count == len(items)
    assert metrics.cached_items == finished_before
    assert [r.cached for r in results[:3]] == [True] * 3
    assert not results[3].cached


def result(latency: float, *, cached: bool, error: str | None = None) -> EvaluationResult:
    return EvaluationResult(
        item_id="x",
        category=Category.SLANG,
        eval_type=EvaluationType.MULTIPLE_CHOICE,
        score=1.0,
        is_correct=True,
        model_response="A",
        target="A",
        latency_seconds=latency,
        cached=cached,
        error=error,
    )


def test_latency_of_cached_answers_is_not_counted() -> None:
    metrics = aggregate_metrics(
        [result(2.0, cached=False), result(4.0, cached=False), result(9.0, cached=True)]
    )

    assert metrics.cached_items == 1
    assert metrics.total_latency_seconds == 6.0
    assert metrics.mean_latency_seconds == 3.0
    assert metrics.graded_items == 3


def test_a_fully_cached_run_has_no_latency() -> None:
    metrics = aggregate_metrics([result(9.0, cached=True), result(5.0, cached=True)])

    assert (metrics.total_latency_seconds, metrics.mean_latency_seconds) == (0.0, 0.0)
    assert metrics.cached_items == 2


def eval_args(output: Path, *extra: str) -> list[str]:
    return [
        "eval",
        "-d",
        SEED,
        "-m",
        "mock",
        "-p",
        "mock",
        "--limit",
        "6",
        "-o",
        str(output),
        *extra,
    ]


def test_a_repeated_run_is_read_from_the_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], isolated_cache: Path
) -> None:
    assert main(eval_args(tmp_path / "first.json")) == 0
    capsys.readouterr()

    assert main(eval_args(tmp_path / "second.json")) == 0

    err = capsys.readouterr().err
    first = json.loads((tmp_path / "first.json").read_text(encoding="utf-8"))
    second = json.loads((tmp_path / "second.json").read_text(encoding="utf-8"))
    assert [r["cached"] for r in first["results"]] == [False] * 6
    assert [r["cached"] for r in second["results"]] == [True] * 6
    assert second["metrics"]["cached_items"] == 6
    assert second["metrics"]["mean_latency_seconds"] == 0.0
    assert second["metrics"]["overall"] == first["metrics"]["overall"]
    assert "ok (cached)" in err
    assert "6 of 6 answers from the cache" in err
    assert str(isolated_cache) in err
    assert len(list(isolated_cache.rglob("*.json"))) == 6


def test_no_cache_neither_reads_nor_writes(tmp_path: Path, isolated_cache: Path) -> None:
    assert main(eval_args(tmp_path / "a.json")) == 0
    assert main(eval_args(tmp_path / "b.json", "--no-cache")) == 0
    assert main(eval_args(tmp_path / "c.json", "--no-cache", "--limit", "8")) == 0

    report = json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))
    assert report["metrics"]["cached_items"] == 0
    assert len(list(isolated_cache.rglob("*.json"))) == 6


def test_cache_dir_flag_chooses_the_folder(tmp_path: Path, isolated_cache: Path) -> None:
    folder = tmp_path / "elsewhere"

    assert main(eval_args(tmp_path / "a.json", "--cache-dir", str(folder))) == 0

    assert len(list(folder.rglob("*.json"))) == 6
    assert not isolated_cache.exists()


def test_concurrency_is_recorded_in_the_report(tmp_path: Path) -> None:
    assert main(eval_args(tmp_path / "a.json", "--concurrency", "3")) == 0

    settings = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))["settings"]
    assert settings["concurrency"] == 3
    assert settings["model_digest"] is None


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_concurrency_must_be_a_positive_number(value: str, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(eval_args(tmp_path / "a.json", "--concurrency", value))


def test_ctrl_c_stops_the_run_and_the_next_run_resumes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupting(model: str, provider: Provider, base_url: str | None = None) -> BaseRunner:
        return first_run

    first_run = InterruptingRunner(stop_at=4, model="mock")
    output = tmp_path / "run.json"
    monkeypatch.setattr(cli, "create_runner", interrupting)

    assert main(eval_args(output)) == 130

    assert not output.exists()
    assert "interrupted" in capsys.readouterr().err
    monkeypatch.undo()
    resumed = MockRunner("mock")
    monkeypatch.setattr(cli, "create_runner", lambda *_: resumed)
    monkeypatch.setenv("CHILANGO_CACHE_DIR", str(tmp_path / "response-cache"))

    assert main(eval_args(output)) == 0

    finished_before = first_run.call_count - 1
    assert finished_before >= 3
    assert finished_before + resumed.call_count == 6
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["metrics"]["cached_items"] == finished_before


def test_judge_answers_are_cached_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    verdict = '{"score": 4, "justification": "bien"}'
    runners: list[MockRunner] = []

    def create(model: str, provider: Provider, base_url: str | None = None) -> BaseRunner:
        runner = MockRunner(model, default_response=verdict if model == "judge" else "B")
        runners.append(runner)
        return runner

    monkeypatch.setattr(cli, "create_runner", create)
    args = ["eval", "-d", SEED, "-m", "mock", "-p", "mock", "-j", "judge"]

    assert main([*args, "-o", str(tmp_path / "a.json")]) == 0
    assert main([*args, "-o", str(tmp_path / "b.json")]) == 0

    first_judge, second_judge = (r for r in runners if r.model_name == "judge")
    assert first_judge.call_count == 11
    assert second_judge.call_count == 0
    report = json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))
    assert report["metrics"]["eval_types"]["rubric_judged"]["n"] == 11
