"""The training pipeline on Vertex AI Pipelines (P4-T6): extract → data checks → train → evaluate against the
champion → register (alias ``challenger``) → promote to ``champion`` only when the gates pass.

Every step is a container step running ``python -m ml.steps`` in the ``ml`` image (docker/Dockerfile.ml), so the
pipeline adds no code of its own: the same commands run locally. Inputs and outputs are pipeline artifacts, so
Vertex ML Metadata records which data produced which model and which evaluation promoted it; the training step
logs its parameters and metrics to Vertex AI Experiments.

    uv run --project ml/pipeline python ml/pipeline/pipeline.py compile [--image IMAGE]
    uv run --project ml/pipeline python ml/pipeline/pipeline.py run --image IMAGE [--wait]

Retraining is one ``run``.
"""

# no `from __future__ import annotations`: kfp reads the component annotations as types

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from kfp import compiler, dsl

PROJECT = os.getenv("GCP_PROJECT", "sentinel-ai-v2")
REGION = os.getenv("GCP_REGION", "us-central1")
BUCKET = f"gs://{PROJECT}-ml"
ROOT = f"{BUCKET}/pipelines"
SERVICE_ACCOUNT = f"sentinel-ml@{PROJECT}.iam.gserviceaccount.com"
EXPERIMENT = os.getenv("SENTINEL_EXPERIMENT", "sentinel-ml")
MODEL_NAME = os.getenv("SENTINEL_MODEL_NAME", "sentinel-models")  # another name: a trial run, apart from the real one
SPEC = Path(__file__).with_name("sentinel_training.json")
IMAGE = os.getenv("SENTINEL_ML_IMAGE", f"{REGION}-docker.pkg.dev/{PROJECT}/sentinel/ml:latest")

ENV = {
    "SENTINEL_GCP_PROJECT": PROJECT,
    "SENTINEL_ML_LOCATION": REGION,
    "SENTINEL_EXPERIMENT": EXPERIMENT,
    "SENTINEL_MODEL_NAME": MODEL_NAME,
}


def _step(task: dsl.PipelineTask, name: str, cpu: str = "2", memory: str = "4G") -> dsl.PipelineTask:
    task.set_display_name(name).set_cpu_limit(cpu).set_memory_limit(memory).set_caching_options(False)
    for key, value in ENV.items():
        task.set_env_variable(key, value)
    return task


def build(image: str) -> object:
    """The pipeline function for one image (kfp needs the image when the component is defined)."""

    @dsl.container_component
    def extract(data: dsl.Output[dsl.Dataset]):
        return dsl.ContainerSpec(
            image=image, command=["python", "-m", "ml.steps", "extract"], args=["--out", data.path]
        )

    @dsl.container_component
    def check(data: dsl.Input[dsl.Dataset], report: dsl.Output[dsl.Metrics]):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "check"],
            args=["--data", data.path, "--report", report.path],
        )

    @dsl.container_component
    def train(
        data: dsl.Input[dsl.Dataset],
        checked: dsl.Input[dsl.Metrics],
        version: str,
        models: dsl.Output[dsl.Model],
        report: dsl.Output[dsl.Metrics],
    ):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "train"],
            args=["--data", data.path, "--out", models.path, "--report", report.path, "--version", version],
        )

    @dsl.container_component
    def drift(
        data: dsl.Input[dsl.Dataset],
        models: dsl.Input[dsl.Model],
        html: dsl.Output[dsl.HTML],
        report: dsl.Output[dsl.Metrics],
    ):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "drift"],
            args=["--data", data.path, "--models", models.path, "--html", html.path, "--report", report.path],
        )

    @dsl.container_component
    def evaluate(
        data: dsl.Input[dsl.Dataset],
        models: dsl.Input[dsl.Model],
        report: dsl.Output[dsl.Metrics],
        decision: dsl.OutputPath(str),
    ):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "evaluate"],
            args=["--data", data.path, "--candidate", models.path, "--report", report.path, "--decision", decision],
        )

    @dsl.container_component
    def register(
        models: dsl.Input[dsl.Model],
        evaluation: dsl.Input[dsl.Metrics],
        trained: dsl.Input[dsl.Metrics],
        version: str,
        registered: dsl.Output[dsl.Artifact],
    ):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "register"],
            args=[
                "--candidate-uri", models.uri,
                "--report", evaluation.path,
                "--train-report", trained.path,
                "--version", version,
                "--image", image,
                "--out", registered.path,
            ],
        )  # fmt: skip

    @dsl.container_component
    def promote(registered: dsl.Input[dsl.Artifact], evaluation: dsl.Input[dsl.Metrics]):
        return dsl.ContainerSpec(
            image=image,
            command=["python", "-m", "ml.steps", "promote"],
            args=["--registered", registered.path, "--evaluation", evaluation.path],
        )

    @dsl.pipeline(name="sentinel-training", description="Sentinel's detectors, incident models and log clusters")
    def sentinel_training(version: str):
        data = _step(extract(), "extract from BigQuery", "1", "2G")
        checked = _step(check(data=data.outputs["data"]), "data checks", "1", "2G")
        trained = _step(
            train(data=data.outputs["data"], checked=checked.outputs["report"], version=version), "train", "4", "8G"
        )
        _step(drift(data=data.outputs["data"], models=trained.outputs["models"]), "drift (Evidently)")
        evaluated = _step(evaluate(data=data.outputs["data"], models=trained.outputs["models"]), "evaluate vs champion")
        registered = _step(
            register(
                models=trained.outputs["models"],
                evaluation=evaluated.outputs["report"],
                trained=trained.outputs["report"],
                version=version,
            ),
            "register (challenger)",
            "1",
            "2G",
        )
        with dsl.If(evaluated.outputs["decision"] == "promote", name="gates passed"):
            _step(
                promote(registered=registered.outputs["registered"], evaluation=evaluated.outputs["report"]),
                "promote to champion",
                "1",
                "2G",
            )

    return sentinel_training


def compile_spec(image: str) -> Path:
    compiler.Compiler().compile(build(image), str(SPEC))
    return SPEC


def _credentials() -> object | None:
    """Application Default Credentials if set up; else the gcloud CLI's login (an hour-long token), as the
    repository's other local tools do."""
    import subprocess

    import google.auth
    import google.auth.exceptions
    from google.oauth2.credentials import Credentials

    try:
        google.auth.default()
        return None
    except google.auth.exceptions.DefaultCredentialsError:
        token = subprocess.run(
            ["gcloud", "auth", "print-access-token"],  # noqa: S607 - gcloud from PATH, local runs only
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return Credentials(token)


def run(image: str, wait: bool) -> str:
    from google.cloud import aiplatform

    version = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    spec = compile_spec(image)
    aiplatform.init(project=PROJECT, location=REGION, staging_bucket=BUCKET, credentials=_credentials())
    job = aiplatform.PipelineJob(
        display_name=f"sentinel-training-{version}",
        template_path=str(spec),
        pipeline_root=ROOT,
        parameter_values={"version": version},
        enable_caching=False,
    )
    job.submit(service_account=SERVICE_ACCOUNT, experiment=EXPERIMENT)
    print(json.dumps({"job": job.resource_name, "version": version, "console": job._dashboard_uri()}))
    if wait:
        job.wait()
    return job.resource_name


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=["compile", "run"])
    p.add_argument("--image", default=IMAGE)
    p.add_argument("--wait", action="store_true")
    args = p.parse_args(argv)
    if args.command == "compile":
        print(compile_spec(args.image))
    else:
        run(args.image, args.wait)
    return 0


if __name__ == "__main__":
    sys.exit(main())
