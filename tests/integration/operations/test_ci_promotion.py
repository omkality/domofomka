"""Проверки CI/CD с локальными подстановками GitHub, GHCR и SSH."""

import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools.operations import ci_image_refs, ci_release, ci_send

REVISION = "a" * 40
OTHER = "b" * 40
VERSION = "2.0.17"
RUNS = f"actions/workflows/{ci_release.CI_WORKFLOW}/runs?head_sha={REVISION}&per_page=50"


@pytest.fixture
def receipt():
    """Подтверждённая пара образов и результат прогона для фиксированного SHA."""
    return {
        "schema": 1,
        "revision": REVISION,
        "version": VERSION,
        "api": ci_release.REGISTRIES["api"] + "@sha256:" + "1" * 64,
        "bot": ci_release.REGISTRIES["bot"] + "@sha256:" + "2" * 64,
        "api_bytes": 250_000_000,
        "bot_bytes": 200_000_000,
        "tests": {"run_id": 41, "attempt": 1, "passed": 970, "skipped": 3},
    }


@pytest.fixture
def gh():
    """Подставить только явно указанные ответы GitHub API."""
    mock = Mock(spec=ci_release.GitHub)
    routes = {}

    def fetch(path, **_: object):
        return routes[path]

    mock.request.side_effect = fetch
    return mock, routes


@pytest.fixture
def verified_run(receipt, gh):
    """Подготовить GitHub run, успешную проверку и небольшой архив манифеста."""
    client, routes = gh
    run = {
        "id": 41,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "head_branch": "master",
        "head_sha": REVISION,
        "head_repository": {"full_name": ci_release.REPOSITORY},
        "path": f".github/workflows/{ci_release.CI_WORKFLOW}",
        "run_attempt": 2,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(ci_release.RECEIPT.name, json.dumps(receipt))
    raw = buffer.getvalue()
    artifact = {
        "id": 100,
        "name": f"verified-images-{REVISION}-1",
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }
    routes.update(
        {
            RUNS: {"workflow_runs": [run]},
            RUNS + "&branch=master": {"workflow_runs": [run]},
            "actions/runs/41/artifacts?per_page=100": {"artifacts": [artifact]},
            "actions/runs/41/attempts/1/jobs?per_page=100": {
                "jobs": [{"name": "trusted-runtime / runtime", "conclusion": "success"}]
            },
            "actions/artifacts/100/zip": raw,
        }
    )
    return client, routes, run, artifact


def test_reuses_successful_artifact_from_earlier_attempt(verified_run, receipt):
    client, _, run, _ = verified_run
    assert run["run_attempt"] == 2
    assert ci_release.find_receipt(client, REVISION, VERSION, master=True) == receipt


@pytest.mark.parametrize("event", ["pull_request", "workflow_run"])
def test_untrusted_event_cannot_supply_a_verified_image(verified_run, event):
    client, _, run, _ = verified_run
    run["event"] = event
    assert ci_release.find_receipt(client, REVISION, VERSION) is None
    assert client.request.call_count == 1


@pytest.mark.parametrize("status", ["failure", "cancelled", None])
def test_prod_requires_successful_final_master_ci(verified_run, status):
    client, _, run, _ = verified_run
    run["conclusion"] = status
    assert ci_release.find_receipt(client, REVISION, VERSION, master=True) is None
    assert client.request.call_count == 1


def test_expired_artifact_and_incomplete_verification_are_ineligible(verified_run):
    client, routes, _, artifact = verified_run
    artifact["expired"] = True
    assert ci_release.find_receipt(client, REVISION, VERSION) is None
    artifact["expired"] = False
    routes["actions/runs/41/attempts/1/jobs?per_page=100"]["jobs"][0]["conclusion"] = "in_progress"
    assert ci_release.find_receipt(client, REVISION, VERSION) is None


def test_artifact_digest_mismatch_fails_closed(verified_run):
    client, _, _, artifact = verified_run
    artifact["digest"] = "sha256:" + "3" * 64
    with pytest.raises(ValueError, match="artifact digest mismatch"):
        ci_release.find_receipt(client, REVISION, VERSION, master=True)


@pytest.mark.parametrize(
    ("key", "changed"), [("revision", OTHER), ("version", "2.0.18"), ("api", "ghcr.io/wrong/api:latest")]
)
def test_receipt_must_match_requested_commit_version_and_registry(receipt, key, changed):
    receipt[key] = changed
    with pytest.raises(ValueError, match="(differ|digest required)"):
        ci_release.validate_receipt(receipt, REVISION, VERSION)


def test_different_registry_digest_cannot_satisfy_an_immutable_reference(receipt, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps({"digest": "sha256:" + "4" * 64}), ""),
    )
    with pytest.raises(ValueError, match="different digest"):
        ci_image_refs.manifests_exist(receipt)


def test_missing_image_cannot_be_replaced_by_a_mutable_tag(receipt, monkeypatch):
    lookup = Mock(return_value=None)
    monkeypatch.setattr(ci_image_refs, "registry_digest", lookup)
    monkeypatch.setattr(ci_image_refs, "identity", lambda: (REVISION, VERSION))
    monkeypatch.setattr("sys.argv", ["ci_image_refs", "confirm"])
    monkeypatch.setenv("DEPLOY_MANIFEST", json.dumps(receipt))
    with pytest.raises(ValueError, match="image missing"):
        ci_image_refs.main()
    lookup.assert_called_once_with(receipt["api"])


def test_registry_outage_is_not_treated_as_an_absent_image(receipt, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "ERROR: unauthorized: authentication required"),
    )
    with pytest.raises(RuntimeError, match="Unable to read image manifest"):
        ci_image_refs.manifests_exist(receipt)


def test_verified_image_config_must_be_the_config_tested_before_push(receipt, monkeypatch):
    original = "sha256:" + "3" * 64
    published = "sha256:" + "4" * 64
    metadata = ci_image_refs.labels(REVISION, VERSION)
    monkeypatch.setattr(
        ci_image_refs,
        "inspect",
        lambda image: {
            "Config": {"Labels": metadata},
            "Id": original if image == original else published,
        },
    )
    monkeypatch.setattr(ci_image_refs, "push_image", lambda *a: receipt["api"])
    monkeypatch.setattr(subprocess, "run", Mock())
    with pytest.raises(ValueError, match="differs from the tested image"):
        ci_image_refs.publish({"api": {"id": original, "reference": None}}, REVISION, VERSION, receipt["tests"])


def test_existing_verified_candidates_are_testable_without_rebuilding(receipt, monkeypatch):
    subprocess_run = Mock()
    monkeypatch.setattr(subprocess, "run", subprocess_run)
    monkeypatch.setattr(
        ci_image_refs,
        "registry_digest",
        lambda tag: (receipt["api"] if "api:" in tag else receipt["bot"]).rsplit("@", 1)[1],
    )
    monkeypatch.setattr(
        ci_image_refs,
        "inspect",
        lambda image: {
            "Config": {"Labels": ci_image_refs.labels(REVISION, VERSION)},
            "Id": "sha256:" + "3" * 64,
        },
    )
    candidates = ci_image_refs.prepare_candidates(REVISION, VERSION, reuse_registry=True)
    assert [candidates[service]["reference"] for service in ("api", "bot")] == [receipt["api"], receipt["bot"]]
    assert [call.args[0][:2] for call in subprocess_run.call_args_list] == [["docker", "pull"], ["docker", "pull"]]


@pytest.fixture
def prod_request(monkeypatch, gh):
    """Имитировать ручной production workflow со включённым переключателем."""
    client, routes = gh
    for name, value in {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/master",
        "TARGET": "prod",
        "OPERATION": "release",
        "PROD_DEPLOY_ENABLED": "true",
        "GITHUB_RUN_ID": "99",
    }.items():
        monkeypatch.setenv(name, value)
    routes["git/ref/heads/master"] = {"object": {"sha": REVISION}}
    return client, routes


def test_stale_prod_job_is_rejected_before_receipt_use(prod_request):
    client, routes = prod_request
    routes["git/ref/heads/master"]["object"]["sha"] = OTHER
    with pytest.raises(ValueError, match="Superseded master revision"):
        ci_release.prepare(client, REVISION, VERSION)
    client.request.assert_called_once_with("git/ref/heads/master")


def test_no_prod_deploy_from_push_or_without_evidence(prod_request, monkeypatch):
    client, routes = prod_request
    routes[RUNS + "&branch=master"] = {"workflow_runs": []}
    with pytest.raises(ValueError, match="No verified images"):
        ci_release.prepare(client, REVISION, VERSION)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    with pytest.raises(ValueError, match="Only ordinary dev"):
        ci_release.prepare(client, REVISION, VERSION)


def test_maintenance_has_no_tested_image_or_release_dependency(prod_request, monkeypatch):
    client, _ = prod_request
    monkeypatch.setenv("OPERATION", "latency-snapshot")
    result = ci_release.prepare(client, REVISION, VERSION)
    assert result == {"environment": "prod", "revision": REVISION, "schema_migrations": 1, "latency_snapshot": True}
    client.request.assert_called_once_with("git/ref/heads/master")


def test_doc_push_cannot_hide_a_runtime_change_pending_on_dev(gh, monkeypatch):
    client, routes = gh
    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    routes["git/ref/heads/dev"] = {"object": {"sha": REVISION}}
    monkeypatch.setattr(ci_release, "docs_only", lambda base, _: base != OTHER)
    monkeypatch.setattr(ci_release, "active_dev", lambda _: OTHER)
    assert ci_release.runtime_needed(client, "push", "refs/heads/dev", {"before": REVISION}, REVISION)
    monkeypatch.setattr(ci_release, "active_dev", lambda _: REVISION)
    assert not ci_release.runtime_needed(client, "push", "refs/heads/dev", {"before": REVISION}, REVISION)


def test_stale_dev_push_is_rejected_before_runtime_checks(gh, monkeypatch):
    client, routes = gh
    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    routes["git/ref/heads/dev"] = {"object": {"sha": OTHER}}
    with pytest.raises(ValueError, match="Superseded dev revision"):
        ci_release.runtime_needed(client, "push", "refs/heads/dev", {"before": OTHER}, REVISION)


def test_unmarked_rollback_or_maintenance_is_not_proof_of_dev_activation(gh):
    client, routes = gh
    routes["deployments?environment=dev&per_page=1"] = [{"sha": REVISION, "id": 4}]
    status = {"state": "success"}
    routes["deployments/4/statuses?per_page=1"] = [status]
    assert ci_release.active_dev(client) is None
    status["environment_url"] = f"{ci_release.REPO_URL}/commit/{REVISION}"
    assert ci_release.active_dev(client) == REVISION
    status["state"] = "in_progress"
    assert ci_release.active_dev(client) is None


def test_release_conflict_does_not_change_tag_or_publish(prod_request, receipt):
    client, routes = prod_request
    routes[f"git/ref/tags/v{VERSION}"] = {"object": {"type": "commit", "sha": OTHER}}
    with pytest.raises(ValueError, match="different commit"):
        ci_release.publish(client, {**receipt, "environment": "prod"}, REVISION, VERSION)
    client.request.assert_called_once_with(f"git/ref/tags/v{VERSION}", allow=(404,))


@pytest.mark.parametrize("same_images", [True, False])
def test_existing_release_requires_the_original_digests(prod_request, receipt, same_images):
    client, routes = prod_request
    routes[f"git/ref/tags/v{VERSION}"] = {"object": {"type": "tag", "sha": OTHER}}
    routes[f"git/tags/{OTHER}"] = {"object": {"type": "commit", "sha": REVISION}}
    existing = {
        "tag_name": "v" + VERSION,
        "draft": False,
        "prerelease": False,
        "body": f"- API {receipt['api']}\n- VK-бот {receipt['bot']}" if same_images else "Другие digest",
    }
    routes[f"releases/tags/v{VERSION}"] = existing
    if same_images:
        ci_release.check_publishable_version(client, receipt)
        assert ci_release.publish(client, {**receipt, "environment": "prod"}, REVISION, VERSION) == existing
    else:
        with pytest.raises(ValueError, match="different image metadata"):
            ci_release.check_publishable_version(client, receipt)
    assert all("data" not in call.kwargs for call in client.request.call_args_list)


@pytest.mark.parametrize(
    "extra", [{"environment": "dev"}, {"latency_snapshot": True}, {"catalog_layout": "street-key-v1"}]
)
def test_non_activation_manifest_cannot_publish(gh, receipt, extra):
    client, _ = gh
    with pytest.raises(ValueError, match="successful application deployment"):
        ci_release.publish(client, {**receipt, "environment": "prod", **extra}, REVISION, VERSION)
    client.request.assert_not_called()


def test_failed_release_publication_can_be_retried_without_redeploy(prod_request, receipt, monkeypatch):
    client, routes = prod_request
    path = f"git/ref/tags/v{VERSION}"
    routes[path] = None
    routes[f"releases/tags/v{VERSION}"] = None
    routes["releases/latest"] = {"tag_name": "v2.0.16"}
    post_release = Mock(side_effect=[RuntimeError("GitHub unavailable"), None])
    monkeypatch.setattr(ci_release, "release_notes", lambda _: "Проверенные исправления")

    def send(route, **kw: object):
        if route == "git/refs":
            assert kw["data"] == {"ref": f"refs/tags/v{VERSION}", "sha": REVISION}
            routes[path] = {"object": {"type": "commit", "sha": REVISION}}
            return routes[path]
        if route == "releases":
            post_release(kw["data"])
            return kw["data"]
        return routes[route]

    client.request.side_effect = send
    deployed = {**receipt, "environment": "prod"}
    with pytest.raises(RuntimeError, match="GitHub unavailable"):
        ci_release.publish(client, deployed, REVISION, VERSION)
    ci_release.publish(client, deployed, REVISION, VERSION)
    assert post_release.call_count == 2
    assert sum(call.args[0] == "git/refs" for call in client.request.call_args_list) == 1


def test_failed_ssh_activation_exports_no_successful_release(tmp_path, monkeypatch, receipt):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ops").mkdir()
    (tmp_path / "ops/deploy.py").write_text("# deploy\n")
    (tmp_path / "compose.deploy.yml").write_text("# compose\n")
    monkeypatch.setattr(ci_send, "identity", lambda: (REVISION, VERSION))
    for key, value in {
        "DEPLOY_MANIFEST": json.dumps({**receipt, "environment": "prod"}),
        "DEPLOY_ENVIRONMENT": "prod",
        "DEPLOY_KEY_FILE": "unused-key",
        "DEPLOY_KNOWN_HOSTS_FILE": "unused-hosts",
        "DEPLOY_HOST": "example.invalid",
        "GITHUB_ACTOR": "ci",
        "GHCR_TOKEN": "unused-registry-token",
    }.items():
        monkeypatch.setenv(key, value)
    exported = Mock()
    monkeypatch.setattr(ci_send, "output", exported)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.CalledProcessError(1, ["ssh"])))
    with pytest.raises(subprocess.CalledProcessError):
        ci_send.main()
    assert Path("release.json").is_file()
    exported.assert_not_called()
