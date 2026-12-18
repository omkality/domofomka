"""Собрать рабочие образы и привязать проверку к их digest в GHCR."""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from xml.etree import ElementTree

from tools.operations.ci_release import DIGEST, RECEIPT, REGISTRIES, REPO_URL, identity, output, validate_receipt

CANDIDATES = Path("ci-image-candidates.json")
FILES = {"api": "Dockerfile.api", "bot": "Dockerfile.vkbot"}
SOURCE = "org.opencontainers.image.source"
REVISION = "org.opencontainers.image.revision"
VERSION = "org.opencontainers.image.version"


def labels(revision: str, version: str) -> dict[str, str]:
    """Пометить образы источником, SHA и версией приложения."""
    return {SOURCE: REPO_URL, REVISION: revision, VERSION: version}


def registry_digest(image: str) -> str | None:
    """Разрешить тег через реестр, отличая отсутствие manifest от ошибки доступа."""
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        reason = result.stderr.lower()
        if "manifest unknown" in reason or f"{image.lower()}: not found" in reason:
            return None
        raise RuntimeError(f"Unable to read image manifest for {image}: {result.stderr.strip()}")
    digest = json.loads(result.stdout)["digest"]
    if not DIGEST.fullmatch(digest):
        raise ValueError(f"{image}: registry did not return an immutable digest")
    if "@" in image and digest != image.rsplit("@", 1)[1]:
        raise ValueError(f"{image}: registry returned a different digest")
    return digest


def inspect(image: str) -> dict:
    """Прочитать config ID и метаданные локального образа."""
    data = json.loads(subprocess.check_output(["docker", "image", "inspect", image], text=True))[0]
    if not DIGEST.fullmatch(data["Id"]):
        raise ValueError("Invalid local image config digest")
    return data


def matches(data: dict, expected: dict[str, str]) -> bool:
    """Проверить все метки, используемые для повторной проверки готового образа."""
    actual = data["Config"].get("Labels") or {}
    return all(actual.get(name) == value for name, value in expected.items())


def prepare_candidates(revision: str, version: str, *, reuse_registry: bool) -> dict:
    """Развернуть локально существующие кандидаты или собрать недостающие."""
    expected = labels(revision, version)
    candidates = {}
    for service, dockerfile in FILES.items():
        registry = REGISTRIES[service]
        digest = registry_digest(f"{registry}:sha-{revision}") if reuse_registry else None
        if digest:
            reference = f"{registry}@{digest}"
            subprocess.run(["docker", "pull", "--quiet", reference], check=True)
            data = inspect(reference)
            if matches(data, expected):
                candidates[service] = {"id": data["Id"], "reference": reference}
                continue
            # До появления метки версии старые теги не были кандидатами нового процесса.
            if (data["Config"].get("Labels") or {}).get(VERSION) is not None:
                raise ValueError(f"{service}: existing candidate has unexpected source, revision or version")
        tag = f"domofomka-{service}-check"
        label_args = [arg for name, value in expected.items() for arg in ("--label", f"{name}={value}")]
        subprocess.run(["docker", "build", *label_args, "-t", tag, "-f", dockerfile, "."], check=True)
        data = inspect(tag)
        if not matches(data, expected):
            raise ValueError(f"{service}: build metadata differs from this commit")
        candidates[service] = {"id": data["Id"], "reference": None}
    return candidates


def expanded_size(reference: str) -> int:
    """Измерить распакованную файловую систему именно выбранного образа."""
    result = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "0:0",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "DAC_READ_SEARCH",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "du",
            reference,
            "-sx",
            "--block-size=1",
            "/",
        ],
        text=True,
    )
    return int(result.split()[0])


def push_image(service: str, image_id: str, revision: str) -> str:
    """Записать успешно проверенный config в GHCR и вернуть неизменяемую ссылку."""
    repository = REGISTRIES[service]
    tag = f"{repository}:sha-{revision}"
    subprocess.run(["docker", "tag", image_id, tag], check=True)
    for attempt in range(3):
        try:
            subprocess.run(["docker", "push", tag], check=True)
            break
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))
    digest = registry_digest(tag)
    if digest is None:
        raise ValueError(f"Published {service} manifest is missing")
    return f"{repository}@{digest}"


def test_results(path: Path) -> dict[str, int]:
    """Сохранить итоги pytest и идентификатор запустившей его попытки CI."""
    root = ElementTree.parse(path).getroot()
    suites = list(root.iter("testsuite"))
    totals = {
        key: sum(int(suite.get(key, "0")) for suite in suites) for key in ("tests", "skipped", "errors", "failures")
    }
    passed = totals["tests"] - totals["skipped"]
    if passed <= 0 or totals["errors"] or totals["failures"]:
        raise ValueError("Cannot verify images without successful runtime tests")
    return {
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "passed": passed,
        "skipped": totals["skipped"],
    }


def publish(candidates: dict, revision: str, version: str, results: dict[str, int]) -> dict:
    """Заверить ровно те config ID, с которыми прошли тесты."""
    receipt = {"schema": 1, "revision": revision, "version": version, "tests": results}
    expected = labels(revision, version)
    for service in REGISTRIES:
        candidate = candidates[service]
        if not matches(inspect(candidate["id"]), expected):
            raise ValueError(f"{service}: tested image metadata changed")
        reference = candidate["reference"] or push_image(service, candidate["id"], revision)
        subprocess.run(["docker", "pull", "--quiet", reference], check=True)
        published = inspect(reference)
        if published["Id"] != candidate["id"] or not matches(published, expected):
            raise ValueError(f"{service}: published config digest differs from the tested image")
        receipt[service] = reference
        receipt[service + "_bytes"] = expanded_size(reference)
    return validate_receipt(receipt, revision, version)


def manifests_exist(receipt: dict) -> bool:
    """Проверить доступность точных manifest без скачивания слоёв."""
    return all(registry_digest(receipt[service]) is not None for service in REGISTRIES)


def main() -> None:
    """Подготовить кандидатов, подтвердить повторное использование или заверить образы."""
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["reuse", "prepare", "publish", "confirm"])
    command = parser.parse_args().command
    revision, version = identity()
    if command == "reuse":
        existing = RECEIPT.is_file() and manifests_exist(
            validate_receipt(json.loads(RECEIPT.read_text()), revision, version)
        )
        output("ready", str(existing).lower())
    elif command == "prepare":
        candidates = prepare_candidates(revision, version, reuse_registry=os.environ.get("PUBLISH_IMAGES") == "true")
        CANDIDATES.write_text(json.dumps(candidates), encoding="utf-8")
        for service, candidate in candidates.items():
            output(service, candidate["id"])
    elif command == "publish":
        receipt = publish(json.loads(CANDIDATES.read_text()), revision, version, test_results(Path("ci-pytest.xml")))
        RECEIPT.write_text(json.dumps(receipt), encoding="utf-8")
    else:
        manifest = json.loads(os.environ["DEPLOY_MANIFEST"])
        if manifest.get("latency_snapshot") or manifest.get("catalog_layout"):
            return
        receipt = validate_receipt({**manifest, "schema": 1}, revision, version)
        if not manifests_exist(receipt):
            raise ValueError("Verified GHCR image missing; refresh CI before deployment")


if __name__ == "__main__":
    main()
