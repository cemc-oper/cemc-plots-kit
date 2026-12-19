import json

import pytest
import reki
from cedarkit.plots.types import AreaRange
from cedarkit.plots.workflow.runtime import PlanExecutionError

from cemc_plots_kit.config import ExprConfig
from cemc_plots_kit.execution import TaskExecutionError, run_task_spec
from cemc_plots_kit.job import create_data_source
from cemc_plots_kit.manifest import write_manifest
from cemc_plots_kit.task_spec import load_task_spec


TASK = """\
api_version: cemc.plots/v2
kind: PlotTask
source:
  dataset: cma_gfs_gmf_cmadaas_mount
  overrides: {storage_base: <storage_base>}
time: {start_time: 2026071600, forecast_time: 24h, forecast_interval: 24h}
runtime: {work_dir: work, output_dir: output, missing: skip}
plots: {cn.t2m: true}
"""


@pytest.fixture
def task_yaml(tmp_path):
    storage_base = tmp_path / "archive"
    storage_base.mkdir()
    return TASK.replace("<storage_base>", json.dumps(str(storage_base)))


def test_owned_provider_receives_task_area_without_modifying_source(tmp_path):
    source = {"kind": "local", "dataset": "cma_gfs_gmf", "root": str(tmp_path)}
    area = AreaRange(95, 125, 20, 45)
    provider = create_data_source(ExprConfig(area=area, source_spec=source))
    try:
        assert provider.region == {"start_longitude": 95, "end_longitude": 125,
                                   "start_latitude": 20, "end_latitude": 45}
        assert source == {"kind": "local", "dataset": "cma_gfs_gmf", "root": str(tmp_path)}
    finally:
        provider.close()


def test_manifest_replace_failure_cleans_temp_and_preserves_previous(tmp_path, monkeypatch):
    path = tmp_path / "task-manifest.json"
    path.write_text("previous", encoding="utf-8")
    monkeypatch.setattr("cemc_plots_kit.manifest.os.replace",
                        lambda *args: (_ for _ in ()).throw(OSError("replace failed")))
    with pytest.raises(OSError, match="replace failed"):
        write_manifest(path, {"status": "new"})
    assert path.read_text(encoding="utf-8") == "previous"
    assert list(tmp_path.glob(".task-manifest.json.*.tmp")) == []


def test_serial_run_writes_atomic_manifest(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml, encoding="utf-8")

    def fake_run_job(config, **kwargs):
        output = config.runtime_config.output_dir / (config.plot_config.plot_name.replace(".", "_") + ".png")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"png")
        return [output]

    monkeypatch.setattr("cemc_plots_kit.execution.run_job", fake_run_job)
    result = run_task_spec(load_task_spec(path), task_file=path)

    manifest = tmp_path / "output/task-manifest.json"
    assert result["status"] == "success"
    assert manifest.exists()
    assert json.loads(manifest.read_text())["task_plan_identity"] == result["task_plan_identity"]
    assert not list(manifest.parent.glob(".*.tmp"))


def test_missing_field_is_skipped_and_recorded(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml, encoding="utf-8")
    monkeypatch.setattr(
        "cemc_plots_kit.execution.run_job",
        lambda config, **kwargs: (_ for _ in ()).throw(reki.QueryError("no_match")),
    )
    result = run_task_spec(load_task_spec(path), task_file=path)
    assert result["status"] == "partial"
    assert {item["reason"] for item in result["results"]} == {"field_missing"}


@pytest.mark.parametrize(
    ("cause", "category", "status"),
    [
        (reki.QueryError("no_match"), "field_missing", "skipped"),
        (reki.QueryError("multiple_matches"), "multiple_matches", "failed"),
        (reki.QueryError("multiple_variables"), "multiple_variables", "failed"),
        (reki.SourceError("decode_failed"), "decode_failed", "failed"),
    ],
)
def test_workflow_read_errors_keep_root_detail_and_node(
    tmp_path, monkeypatch, cause, category, status, task_yaml
):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml, encoding="utf-8")
    providers = []

    def failing_job(config, *, data_source, **kwargs):
        providers.append(data_source)
        raise PlanExecutionError("temperature", "cn.t2m", "recipe.yaml:12", "read failed", cause=cause)

    monkeypatch.setattr("cemc_plots_kit.execution.run_job", failing_job)
    if status == "skipped":
        result = run_task_spec(load_task_spec(path), task_file=path)
        assert result["status"] == "partial"
    else:
        with pytest.raises(TaskExecutionError, match=category):
            run_task_spec(load_task_spec(path), task_file=path)
    manifest = json.loads((tmp_path / "output/task-manifest.json").read_text())
    assert len(providers) == len(manifest["results"]) == 2
    assert providers[0] is providers[1]
    with pytest.raises(RuntimeError, match="closed"):
        providers[0].check_many(())
    for item in manifest["results"]:
        assert item["status"] == status
        assert item["error"]["code"] == category
        assert item["error"]["detail"]["code"] == cause.code
        assert item["workflow_error"]["node_id"] == "temperature"


def test_recipe_errors_fail_even_when_missing_is_skip(tmp_path, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml.replace("cn.t2m: true", "cn.unknown: true"), encoding="utf-8")
    with pytest.raises(TaskExecutionError, match="recipe_error"):
        run_task_spec(load_task_spec(path), task_file=path)
    manifest = json.loads((tmp_path / "output/task-manifest.json").read_text())
    assert manifest["status"] == "failed"
    assert {item["error"]["code"] for item in manifest["results"]} == {"recipe_error"}


def test_shared_reads_reuses_one_provider_and_can_be_disabled(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml, encoding="utf-8")
    providers = []

    def fake_run_job(config, *, data_source=None, evidence=None):
        providers.append(data_source)
        return []

    monkeypatch.setattr("cemc_plots_kit.execution.run_job", fake_run_job)
    shared = run_task_spec(load_task_spec(path), task_file=path)
    assert len(providers) == 2
    assert providers[0] is providers[1]
    assert shared["sharing"]["shared_reads"] is True
    with pytest.raises(RuntimeError, match="closed"):
        providers[0].check_many(())

    providers.clear()
    path.write_text(task_yaml.replace("missing: skip", "missing: skip, shared_reads: false"), encoding="utf-8")
    unshared = run_task_spec(load_task_spec(path), task_file=path)
    assert providers == [None, None]
    assert unshared["sharing"]["shared_reads"] is False


def test_multiple_workers_rebuild_providers_and_keep_result_order(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml.replace("missing: skip", "missing: skip, workers: 2"), encoding="utf-8")
    providers = []

    class Future:
        def __init__(self, value):
            self.value = value

        def result(self):
            return self.value

        def cancel(self):
            return False

    class InlineProcessPool:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, function, *args):
            return Future(function(*args))

    def fake_run_job(config, *, data_source=None, evidence=None):
        providers.append(data_source)
        return []

    monkeypatch.setattr("cemc_plots_kit.execution.ProcessPoolExecutor", InlineProcessPool)
    monkeypatch.setattr("cemc_plots_kit.execution.run_job", fake_run_job)
    result = run_task_spec(load_task_spec(path), task_file=path)

    assert len(providers) == 2
    assert providers[0] is not providers[1]
    assert [item["job_id"] for item in result["results"]] == [
        "cn.t2m:P0DT0H0M0S:44136fa355b3",
        "cn.t2m:P1DT0H0M0S:44136fa355b3",
    ]
    assert result["sharing"]["worker_groups"] == 2


def test_serial_failure_does_not_contaminate_following_job(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml.replace("missing: skip", "missing: fail"), encoding="utf-8")
    seen = []

    def fake_run_job(config, *, data_source=None, evidence=None):
        seen.append((config.time_config.forecast_time, data_source))
        if len(seen) == 1:
            raise RuntimeError("first job failed")
        return []

    monkeypatch.setattr("cemc_plots_kit.execution.run_job", fake_run_job)
    with pytest.raises(TaskExecutionError, match="first job failed"):
        run_task_spec(load_task_spec(path), task_file=path)
    manifest = json.loads((tmp_path / "output/task-manifest.json").read_text())
    assert [item["status"] for item in manifest["results"]] == ["failed", "success"]
    assert len(seen) == 2 and seen[0][1] is seen[1][1]
    assert seen[0][1].cache_info["entries"] == 0


def test_worker_failure_keeps_later_future_and_region_local(tmp_path, monkeypatch, task_yaml):
    path = tmp_path / "task.yaml"
    path.write_text(task_yaml.replace("missing: skip", "missing: fail, workers: 2") +
                    "area: {start_longitude: 95, end_longitude: 125, start_latitude: 20, end_latitude: 45}\n",
                    encoding="utf-8")
    seen = []

    class Future:
        def __init__(self, value=None, error=None):
            self.value, self.error = value, error

        def result(self):
            if self.error:
                raise self.error
            return self.value

        def cancel(self):
            return False

    class InlineProcessPool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def submit(self, function, group, source, shared, storage, region):
            seen.append((group, region))
            if len(seen) == 1:
                return Future(error=RuntimeError("worker failed"))
            return Future(value=[(group[0][0], {"job_id": group[0][1], "status": "success", "outputs": []})])

    monkeypatch.setattr("cemc_plots_kit.execution.ProcessPoolExecutor", InlineProcessPool)
    with pytest.raises(TaskExecutionError, match="worker failed"):
        run_task_spec(load_task_spec(path), task_file=path)
    manifest = json.loads((tmp_path / "output/task-manifest.json").read_text())
    assert [item["status"] for item in manifest["results"]] == ["failed", "success"]
    assert all(region["start_longitude"] == 95 for _, region in seen)
