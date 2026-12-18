"""Политика проверки, продвижения образов и публикации выпуска в GitHub Actions."""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tomllib
import zipfile
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPOSITORY = "omkality/domofomka"
REPO_URL = f"https://github.com/{REPOSITORY}"
CI_WORKFLOW = "dev-tests.yml"
RECEIPT = Path("verified-images.json")
REGISTRIES = {name: f"ghcr.io/{REPOSITORY}-{suffix}" for name, suffix in (("api", "api"), ("bot", "vkbot"))}
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", re.ASCII)


class GitHub:
    """Обращаться только к API текущего репозитория."""

    def __init__(self, token: str) -> None:
        """Хранить краткоживущий токен Actions только в памяти."""
        self.token = token

    def request(
        self, path: str, *, data: dict | None = None, allow: tuple[int, ...] = (), archive: bool = False
    ) -> Any:
        """Получить JSON или малый ZIP, не передавая токен по редиректу."""
        request = Request(
            f"https://api.github.com/repos/{REPOSITORY}/{path}",
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urlopen(request, timeout=20) as response:
                if not archive:
                    return json.load(response) if response.status != 204 else None
                raw = response.read(65537)
        except HTTPError as error:
            if error.code in allow:
                return None
            raise RuntimeError(f"GitHub API {path.partition('?')[0]} returned HTTP {error.code}") from None
        if len(raw) > 65536:
            raise ValueError("Verified images artifact is too large")
        return raw


def output(name: str, value: str) -> None:
    """Вывести проверенное однострочное значение для следующего шага."""
    if "\n" in value or "\r" in value:
        raise ValueError("Actions output must be a single line")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{name}={value}\n")


def identity() -> tuple[str, str]:
    """Прочитать полный SHA и версию разворачиваемого приложения."""
    revision = os.environ["GITHUB_SHA"]
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if not SHA.fullmatch(revision) or not VERSION.fullmatch(version):
        raise ValueError("A full commit SHA and stable application version are required")
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise ValueError("Unexpected repository")
    return revision, version


def validate_receipt(value: dict, revision: str, version: str) -> dict:
    """Проверить ревизию, версию, оба digest, размеры и результат тестов."""
    if value.get("schema") != 1 or value.get("revision") != revision or value.get("version") != version:
        raise ValueError("Verified images differ from the requested commit or version")
    for name, registry in REGISTRIES.items():
        repository, separator, digest = value.get(name, "").partition("@")
        if repository != registry or not separator or not DIGEST.fullmatch(digest):
            raise ValueError(f"{name}: verified GHCR digest required")
        size = value.get(name + "_bytes")
        if type(size) is not int or not 0 < size <= 1073741824:
            raise ValueError(f"{name}: expanded image size out of bounds")
    tests = value.get("tests", {})
    for key in ("run_id", "attempt", "passed"):
        if type(tests.get(key)) is not int or tests[key] <= 0:
            raise ValueError("Successful tests and their provenance are required")
    if type(tests.get("skipped")) is not int or tests["skipped"] < 0:
        raise ValueError("Invalid skipped tests count")
    return value


def read_artifact(gh: GitHub, artifact: dict, revision: str, version: str) -> dict | None:
    """Проверить контрольную сумму ZIP перед чтением его единственной записи."""
    raw = gh.request(f"actions/artifacts/{artifact['id']}/zip", allow=(404, 410), archive=True)
    if raw is None:
        return None
    if "sha256:" + hashlib.sha256(raw).hexdigest() != artifact.get("digest"):
        raise ValueError("Verified images artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) != 1 or members[0].filename != RECEIPT.name or members[0].file_size > 8192:
            raise ValueError("Unexpected verified images artifact layout")
        value = json.loads(archive.read(members[0]))
    return validate_receipt(value, revision, version)


def find_receipt(gh: GitHub, revision: str, version: str, *, master: bool = False) -> dict | None:
    """Найти манифест от успешной проверки в доверенном workflow для заданного SHA."""
    params = {"head_sha": revision, "per_page": 50}
    if master:
        params["branch"] = "master"
    runs = gh.request(f"actions/workflows/{CI_WORKFLOW}/runs?" + urlencode(params))["workflow_runs"]
    for run in runs:
        if (
            run["event"] not in {"push", "workflow_dispatch"}
            or run["head_branch"] not in {"dev", "master"}
            or (master and run["head_branch"] != "master")
            or run["head_sha"] != revision
            or (run.get("head_repository") or {}).get("full_name") != REPOSITORY
            or run["path"].split("@", 1)[0] != f".github/workflows/{CI_WORKFLOW}"
        ):
            continue
        if master and (run["status"] != "completed" or run["conclusion"] != "success"):
            return None
        prefix = f"verified-images-{revision}-"
        artifacts = gh.request(f"actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
        for artifact in artifacts:
            attempt = artifact["name"].removeprefix(prefix)
            if (
                artifact.get("expired")
                or not artifact["name"].startswith(prefix)
                or not re.fullmatch(r"[1-9]\d*", attempt)
            ):
                continue
            if int(attempt) > run["run_attempt"]:
                raise ValueError("Artifact attempt differs from GitHub Actions metadata")
            jobs = gh.request(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100", allow=(404, 410))
            if jobs is None or not any(
                job["name"] == "trusted-runtime / runtime" and job["conclusion"] == "success" for job in jobs["jobs"]
            ):
                continue
            receipt = read_artifact(gh, artifact, revision, version)
            if receipt is not None:
                return receipt
        if master:
            return None
    return None


def current_head(gh: GitHub, target: str, revision: str) -> None:
    """Защитить очередь выкладок от запуска с уже заменённым коммитом."""
    if target not in {"dev", "prod"}:
        raise ValueError("Invalid deployment environment")
    branch = "dev" if target == "dev" else "master"
    if os.environ.get("GITHUB_REF") != f"refs/heads/{branch}":
        raise ValueError(f"{target} deployment requires {branch}")
    if gh.request(f"git/ref/heads/{branch}")["object"]["sha"] != revision:
        raise ValueError(f"Superseded {branch} revision; start a new workflow on the current head")


def active_dev(gh: GitHub) -> str | None:
    """Прочитать SHA последнего подтверждённого переключения dev."""
    deployments = gh.request("deployments?environment=dev&per_page=1")
    if not deployments:
        return None
    latest = deployments[0]
    statuses = gh.request(f"deployments/{latest['id']}/statuses?per_page=1")
    revision = latest["sha"]
    if (
        SHA.fullmatch(revision)
        and statuses
        and statuses[0]["state"] == "success"
        and statuses[0].get("environment_url") == f"{REPO_URL}/commit/{revision}"
    ):
        return revision
    return None


def docs_only(base: str, revision: str) -> bool:
    """Разрешить пропуск runtime только при доказанном изменении одних текстов и схем."""
    if not SHA.fullmatch(base) or base == "0" * 40:
        return False
    fetched = subprocess.run(
        ["git", "fetch", "--no-tags", "--depth=1", "origin", base], capture_output=True, check=False
    )
    if fetched.returncode:
        return False
    changed = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", base, revision])
    return all(
        path.startswith(b"docs/") or path in {b"README.md", b"AGENTS.md", b"CHANGELOG.md"}
        for path in changed.split(b"\0")
        if path
    )


def runtime_needed(gh: GitHub, event: str, ref: str, details: dict, revision: str) -> bool:
    """Не пропустить на dev ещё не доставленный код при следующем push документации."""
    if event == "pull_request":
        return not docs_only(details["pull_request"]["base"]["sha"], revision)
    if ref not in {"refs/heads/dev", "refs/heads/master"} or event not in {"push", "workflow_dispatch"}:
        raise ValueError("CI is limited to dev, master and pull requests")
    if event == "workflow_dispatch":
        return True
    if ref == "refs/heads/dev":
        current_head(gh, "dev", revision)
    if not docs_only(details.get("before", ""), revision):
        return True
    if ref == "refs/heads/master":
        return False
    active = active_dev(gh)
    return active is None or not docs_only(active, revision)


def release_notes(version: str) -> str:
    """Взять подготовленные русские заметки из того же коммита, что и образы."""
    source = Path("CHANGELOG.md").read_text(encoding="utf-8")
    heading = re.search(rf"(?m)^## v?{re.escape(version)}\s*$", source)
    notes = re.split(r"(?m)^## ", source[heading.end() :], maxsplit=1)[0].strip() if heading else ""
    if not notes or len(notes) > 16000:
        raise ValueError(f"Add release notes for {version} to CHANGELOG.md")
    return notes


def tag_revision(gh: GitHub, tag: str) -> str | None:
    """Разыменовать обычный или аннотированный тег."""
    ref = gh.request(f"git/ref/tags/{tag}", allow=(404,))
    if ref is None:
        return None
    ref = ref["object"]
    for _ in range(5):
        if ref["type"] == "commit" and SHA.fullmatch(ref["sha"]):
            return ref["sha"]
        if ref["type"] != "tag":
            break
        ref = gh.request(f"git/tags/{ref['sha']}")["object"]
    raise ValueError(f"Invalid target for {tag}")


def check_tag(gh: GitHub, tag: str, revision: str) -> str | None:
    """Остановить выпуск при конфликтующем теге."""
    existing = tag_revision(gh, tag)
    if existing is not None and existing != revision:
        raise ValueError(f"{tag} already refers to a different commit")
    return existing


def check_release(release: dict, tag: str, manifest: dict) -> None:
    """Защитить опубликованную версию и её digest от повторного использования."""
    if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
        raise ValueError("Existing release is incompatible with a stable production deployment")
    lines = (release.get("body") or "").splitlines()
    if f"- API {manifest['api']}" not in lines or f"- VK-бот {manifest['bot']}" not in lines:
        raise ValueError(f"{tag} already has a release with different image metadata")


def check_publishable_version(gh: GitHub, manifest: dict) -> None:
    """Сверить тег и ранее опубликованные digest перед деплоем prod."""
    tag = "v" + manifest["version"]
    if check_tag(gh, tag, manifest["revision"]) is not None:
        existing = gh.request(f"releases/tags/{tag}", allow=(404,))
        if existing is not None:
            check_release(existing, tag, manifest)


def prepare(gh: GitHub, revision: str, version: str) -> dict:
    """Подготовить одобренный сценарий до выдачи runner секретов SSH."""
    target, operation = os.environ["TARGET"], os.environ["OPERATION"]
    event = os.environ["GITHUB_EVENT_NAME"]
    current_head(gh, target, revision)
    if target == "prod" and os.environ.get("PROD_DEPLOY_ENABLED") != "true":
        raise ValueError("PROD_DEPLOY_ENABLED is required")
    if event == "push" and (target, operation) != ("dev", "deploy"):
        raise ValueError("Only ordinary dev deployment is allowed on push")
    if event not in {"push", "workflow_dispatch"}:
        raise ValueError("Deployment requires dev push or an explicit dispatch")
    result: dict[str, Any] = {"environment": target, "revision": revision, "schema_migrations": 1}
    followup = os.environ.get("LATENCY_FOLLOWUP") == "true"
    if operation in {"latency-snapshot", "optimize-catalog"}:
        if followup or (operation == "optimize-catalog" and target != "dev"):
            raise ValueError("Invalid maintenance request")
        if operation == "latency-snapshot":
            result["latency_snapshot"] = True
        else:
            result["catalog_layout"] = "street-key-v1"
        return result
    if (target, operation) not in {("dev", "deploy"), ("prod", "release")}:
        raise ValueError("Choose deploy for dev or release for prod")
    supplied = os.environ.get("VERIFIED_IMAGES", "")
    if supplied and event != "push":
        raise ValueError("Manual deployment resolves a verified CI run")
    receipt = json.loads(supplied) if supplied else find_receipt(gh, revision, version, master=target == "prod")
    if receipt is None:
        raise ValueError("No verified images for this SHA. Run CI on the current branch to refresh the manifest")
    validated = validate_receipt(receipt, revision, version)
    result.update({k: validated[k] for k in ("version", "api", "bot", "api_bytes", "bot_bytes", "tests")})
    if operation == "release":
        check_publishable_version(gh, result)
        release_notes(version)
    if followup:
        result["latency_followup"] = True
    return result


def publish(gh: GitHub, deployed: dict, revision: str, version: str) -> dict:
    """Создать или повторно подтвердить Release для уже активированного prod."""
    if (
        deployed.get("environment") != "prod"
        or deployed.get("revision") != revision
        or deployed.get("version") != version
        or deployed.get("latency_snapshot")
        or deployed.get("catalog_layout")
    ):
        raise ValueError("Release requires a successful application deployment on prod")
    validate_receipt({**deployed, "schema": 1}, revision, version)
    tag = "v" + version
    if check_tag(gh, tag, revision) is None:
        gh.request("git/refs", data={"ref": f"refs/tags/{tag}", "sha": revision}, allow=(422,))
    if check_tag(gh, tag, revision) != revision:
        raise ValueError("Cannot create the release tag")
    route = f"releases/tags/{tag}"
    release = gh.request(route, allow=(404,))
    if release is None:
        latest = gh.request("releases/latest", allow=(404,))
        previous = latest["tag_name"].removeprefix("v") if latest else ""
        make_latest = not VERSION.fullmatch(previous) or tuple(map(int, previous.split("."))) < tuple(
            map(int, version.split("."))
        )
        notes = release_notes(version)
        run_url = f"{REPO_URL}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        artifact_url = f"{REPO_URL}/actions/runs/{deployed['tests']['run_id']}"
        body = (
            f"{notes}\n\n[Коммит]({REPO_URL}/commit/{revision}) · [Проверки образов]({artifact_url})"
            f" · [Выкладка prod]({run_url}) · [Документация](https://omkality.github.io/domofomka/)\n\n"
            f"- API {deployed['api']}\n- VK-бот {deployed['bot']}"
        )
        release = gh.request(
            "releases",
            data={
                "tag_name": tag,
                "target_commitish": revision,
                "name": tag,
                "body": body,
                "draft": False,
                "prerelease": False,
                "make_latest": str(make_latest).lower(),
            },
            allow=(422,),
        ) or gh.request(route)
    check_release(release, tag, deployed)
    if check_tag(gh, tag, revision) != revision:
        raise ValueError("Release tag differs from the deployed revision")
    return release


def main() -> None:
    """Применить правило одного шага CI/CD."""
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["classify", "lookup", "prepare", "guard", "publish", "refresh-docs"])
    command = parser.parse_args().command
    revision, version = identity()
    gh = GitHub(os.environ["GH_TOKEN"])
    if command == "classify":
        details = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        needed = runtime_needed(gh, os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"], details, revision)
        output("runtime", str(needed).lower())
    elif command == "lookup":
        receipt = find_receipt(gh, revision, version)
        if receipt is not None:
            RECEIPT.write_text(json.dumps(receipt), encoding="utf-8")
        output("found", str(receipt is not None).lower())
    elif command == "prepare":
        output("manifest", json.dumps(prepare(gh, revision, version), separators=(",", ":")))
    elif command == "guard":
        current_head(gh, os.environ["TARGET"], revision)
        if os.environ["TARGET"] == "prod" and os.environ.get("PROD_DEPLOY_ENABLED") != "true":
            raise ValueError("PROD_DEPLOY_ENABLED is required")
        if os.environ.get("OPERATION") == "release":
            manifest = json.loads(os.environ["DEPLOY_MANIFEST"])
            validate_receipt({**manifest, "schema": 1}, revision, version)
            check_publishable_version(gh, manifest)
    elif command == "publish":
        release = publish(gh, json.loads(os.environ["DEPLOYED_MANIFEST"]), revision, version)
        output("url", release["html_url"])
    else:
        gh.request("actions/workflows/documentation-release.yml/dispatches", data={"ref": "dev"})


if __name__ == "__main__":
    main()
