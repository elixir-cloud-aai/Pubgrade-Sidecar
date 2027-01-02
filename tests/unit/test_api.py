"""Tests for the responses of the API, through the app as FOCA creates it."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

from connexion import App
from kubernetes.client.rest import ApiException
from munch import DefaultMunch
import pytest

from pubgrade_sidecar import app as sidecar_app
from pubgrade_sidecar import controllers
from pubgrade_sidecar.errors import exceptions

READ = "kubernetes.client.AppsV1Api.read_namespaced_deployment"
URL = "/deployment/tesk-api"
TOKEN = {"X-Access-Token": "test-token"}
BODY = {"image_name": "elixircloud/tesk-api", "tag": "1.2.0"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    """Create a test client of the app, as Gunicorn creates the app.

    The app is created in another working directory, as it must not depend
    on it.

    Args:
        monkeypatch: Fixture for changing the working directory.
        tmp_path: Empty directory, as the working directory.

    Yields:
        The test client.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(controllers, "_executor", MagicMock())
    controllers._deliveries.clear()
    app = sidecar_app.create_app()
    yield app.app.test_client()
    controllers._deliveries.clear()


def deployment(image: str) -> DefaultMunch:
    """Build a healthy Deployment as returned by the Kubernetes client.

    Args:
        image: Image of the first container.

    Returns:
        Object with the attributes used by the controllers.
    """
    return DefaultMunch.fromDict(
        {
            "metadata": {"generation": 1},
            "spec": {
                "replicas": 1,
                "template": {"spec": {"containers": [{"image": image}]}},
            },
            "status": {
                "observed_generation": 1,
                "updated_replicas": 1,
                "replicas": 1,
                "available_replicas": 1,
            },
        }
    )


@pytest.mark.parametrize(
    "request_args,code",
    [
        ({"method": "GET", "headers": {}}, 400),
        ({"method": "GET", "headers": {"X-Access-Token": "wrong"}}, 401),
        ({"method": "PUT", "headers": {"X-Access-Token": "wrong"}, "json": BODY}, 401),
        ({"method": "PUT", "headers": TOKEN, "json": {}}, 400),
        (
            {
                "method": "PUT",
                "headers": TOKEN,
                "data": "x",
                "content_type": "text/plain",
            },
            415,
        ),
        ({"method": "POST", "headers": TOKEN}, 405),
    ],
)
def test_client_errors(client: Any, request_args: dict[str, Any], code: int) -> None:
    """Test that wrong requests get the status code for client errors."""
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")):
        assert client.open(URL, **request_args).status_code == code


@pytest.mark.parametrize("status,code", [(404, 404), (403, 403), (503, 500)])
def test_kubernetes_errors(client: Any, status: int, code: int) -> None:
    """Test that only a missing deployment or right is a client error."""
    with patch(READ, side_effect=ApiException(status=status)):
        assert client.get(URL, headers=TOKEN).status_code == code
        assert client.put(URL, headers=TOKEN, json=BODY).status_code == code


@pytest.mark.parametrize("status,code", [(404, 404), (403, 403), (503, 500)])
def test_kubernetes_errors_of_list(client: Any, status: int, code: int) -> None:
    """Test that listing treats Kubernetes errors the same way."""
    error = ApiException(status=status)
    with patch(
        "kubernetes.client.AppsV1Api.list_namespaced_deployment", side_effect=error
    ):
        assert client.get("/deployment", headers=TOKEN).status_code == code


@pytest.mark.parametrize("path", [URL, "/deployment"])
def test_delete_not_allowed(client: Any, path: str) -> None:
    """Test that `DELETE` (removed in API 4.0.0) deletes nothing and gets a 405.

    Args:
        client: Test client of the app.
        path: Path of the request.
    """
    with patch("kubernetes.client.CoreV1Api.delete_namespaced_pod") as delete_pod:
        response = client.delete(path, headers=TOKEN)
    assert response.status_code == 405
    assert response.content_type == "application/problem+json"
    assert response.json["status"] == 405
    assert "DELETE" not in response.headers["Allow"]
    delete_pod.assert_not_called()


def test_notification_accepted(client: Any) -> None:
    """Test that a notification for the deployment's repository is accepted."""
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")):
        response = client.put(URL, headers=TOKEN, json=BODY)
    assert response.status_code == 202
    assert response.json["image"] == "elixircloud/tesk-api:1.2.0"


@pytest.mark.parametrize(
    "image", ["other/image:1.0", "quay.io/elixircloud/tesk-api:1.1.0"]
)
def test_notification_rejected(client: Any, image: str) -> None:
    """Test that a notification that can't apply changes nothing."""
    with patch(READ, return_value=deployment(image)):
        response = client.put(URL, headers=TOKEN, json=BODY)
    assert response.status_code == 409
    cast(MagicMock, controllers._executor).submit.assert_not_called()


def test_notification_for_other_registry(client: Any) -> None:
    """Test that images of other registries are accepted."""
    image = "quay.io/org/app"
    with patch(READ, return_value=deployment(f"{image}:1.0")):
        response = client.put(
            URL, headers=TOKEN, json={"image_name": image, "tag": "2.0"}
        )
    assert response.status_code == 202
    assert response.json["image"] == f"{image}:2.0"


def test_status_report(client: Any) -> None:
    """Test the status report of a healthy deployment."""
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")):
        response = client.get(URL, headers=TOKEN)
    assert response.status_code == 200
    assert response.json == {
        "image": "elixircloud/tesk-api:1.1.0",
        "status": "complete",
        "replicas": 1,
        "updated_replicas": 1,
        "available_replicas": 1,
    }


@pytest.mark.parametrize(
    "request_args,code",
    [
        ({"headers": {"X-Access-Token": "wrong"}}, 401),
        ({"headers": {}}, 400),
    ],
)
def test_errors_are_problem_details(
    client: Any, request_args: dict[str, Any], code: int
) -> None:
    """Test that errors are problem details (RFC 9457), with title and status."""
    response = client.get(URL, **request_args)
    assert response.status_code == code
    assert response.mimetype == "application/problem+json"
    assert response.json["status"] == code
    assert response.json["title"]


def test_invalid_request_names_invalid_fields(client: Any) -> None:
    """Test that invalid requests name the invalid fields, not their values."""
    body = {"image_name": "elixircloud/tesk-api", "tag": 123}
    response = client.put(URL, headers={}, json=body)
    assert response.status_code == 400
    assert response.json["detail"] == (
        "Invalid fields: #/tag (invalid-type); X-Access-Token (required)"
    )
    assert [error["code"] for error in response.json["errors"]] == [
        "invalid-type",
        "required",
    ]
    assert "123" not in response.get_data(as_text=True)


def test_unknown_query_parameter_rejected(client: Any) -> None:
    """Test that unknown query parameters are named as invalid fields."""
    response = client.put(URL, headers=TOKEN, json=BODY, query_string={"zzz": "1"})
    assert response.status_code == 400
    assert response.json["detail"] == "Invalid fields: zzz (unknown-parameter)"
    assert response.json["errors"] == [
        {"detail": "Is not allowed.", "parameter": "zzz", "code": "unknown-parameter"}
    ]
    cast(MagicMock, controllers._executor).submit.assert_not_called()


@pytest.mark.parametrize(
    "method,path,code,detail",
    [
        ("GET", "/unknown", 404, "The requested resource wasn't found."),
        ("POST", URL, 405, "The method is not allowed."),
    ],
)
def test_routing_errors_mapped(
    client: Any, method: str, path: str, code: int, detail: str
) -> None:
    """Test that Flask's routing errors get the mapped problem details.

    Flask raises Werkzeug's classes, which the map covers through those of
    `foca.errors` that derive from them.
    """
    response = client.open(path, method=method, headers=TOKEN)
    assert response.status_code == code
    assert response.json["status"] == code
    assert response.json["detail"] == detail


def test_exception_map_without_werkzeug_classes() -> None:
    """Test that the exception map has no Werkzeug classes.

    FOCA logs them as deprecated; they stop working without Flask.
    """
    modules = {cls.__module__ for cls in exceptions.exceptions}
    assert not any(module.startswith("werkzeug") for module in modules)


def test_request_body_size_limited(client: Any) -> None:
    """Test that request bodies larger than the configured limit are refused."""
    body = {"image_name": "x" * 70000, "tag": "1.2.0"}
    response = client.put(URL, headers=TOKEN, json=body)
    assert response.status_code == 413
    assert response.mimetype == "application/problem+json"
    assert response.json["status"] == 413
    assert response.json["detail"] == (
        "The request body is larger than the configured limit."
    )
    cast(MagicMock, controllers._executor).submit.assert_not_called()


def test_create_app() -> None:
    """Test that the factory creates the Connexion app with the sidecar's API."""
    app = sidecar_app.create_app()
    assert isinstance(app, App)
    rules = {rule.rule for rule in app.app.url_map.iter_rules()}
    assert "/deployment/<deployment_name>" in rules


def test_main_runs_development_server() -> None:
    """Test that `main()` runs the development server on the configured port."""
    with patch.object(App, "run") as run:
        sidecar_app.main()
    run.assert_called_once_with(port=8080)


def test_notification_for_all_deployments(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that a notification for all deployments is routed and validated."""
    monkeypatch.setenv("TARGET_DEPLOYMENTS", "tesk-api")
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")) as read:
        read.return_value.metadata.name = "tesk-api"
        response = client.put("/deployment", headers=TOKEN, json=BODY)
        assert response.status_code == 202
        assert response.json["deployments"] == [
            {"name": "tesk-api", "image": "elixircloud/tesk-api:1.2.0"}
        ]
        assert client.put("/deployment", headers=TOKEN, json={}).status_code == 400
        other = {**BODY, "image_name": "elixircloud/other"}
        assert client.put("/deployment", headers=TOKEN, json=other).status_code == 404


@pytest.mark.parametrize(
    "image_name",
    [
        "elixircloud/tesk-api:1.2.0",
        "elixircloud/tesk-api@sha256:" + "0" * 64,
        "registry:5000/org/app:1.2.0",
    ],
)
@pytest.mark.parametrize("url", [URL, "/deployment"])
def test_notification_with_tag_in_name_rejected(
    client: Any, image_name: str, url: str
) -> None:
    """Test that an image name with a tag or digest gets a 400."""
    body = {"image_name": image_name, "tag": "1.2.0"}
    with patch(READ) as read:
        assert client.put(url, headers=TOKEN, json=body).status_code == 400
    read.assert_not_called()
    cast(MagicMock, controllers._executor).submit.assert_not_called()


def test_notification_with_registry_port_accepted(client: Any) -> None:
    """Test that the port of a registry isn't taken for a tag."""
    image = "registry:5000/org/app"
    with patch(READ, return_value=deployment(f"{image}:1.0")):
        response = client.put(
            URL, headers=TOKEN, json={"image_name": image, "tag": "2.0"}
        )
    assert response.status_code == 202
    assert response.json["image"] == f"{image}:2.0"


@pytest.mark.parametrize("method,body,code", [("get", None, 200), ("put", BODY, 202)])
def test_other_deployments_refused(
    client: Any, monkeypatch: pytest.MonkeyPatch, method: str, body: Any, code: int
) -> None:
    """Test that only the deployments in `TARGET_DEPLOYMENTS` can be used."""
    monkeypatch.setenv("TARGET_DEPLOYMENTS", "tesk-api, tesk-worker")
    call = getattr(client, method)
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")) as read:
        response = call("/deployment/other", headers=TOKEN, json=body)
        assert response.status_code == 403
        read.assert_not_called()
        response = call("/deployment/tesk-worker", headers=TOKEN, json=body)
        assert response.status_code == code
        read.assert_called_once()


def test_list_limited_to_targets(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that `GET /deployment` lists the deployments in `TARGET_DEPLOYMENTS`.

    They are read one by one (the chart's Role can't list deployments), and
    those that don't exist are left out; names given twice are read once.
    """
    monkeypatch.setenv("TARGET_DEPLOYMENTS", "tesk-api,missing, tesk-api")
    monkeypatch.delenv("DEPLOYMENT_LABEL", raising=False)

    def read(name: str, namespace: str, **kwargs: Any) -> DefaultMunch:
        """Read a deployment; `missing` doesn't exist.

        Args:
            name: Name of the deployment.
            namespace: Namespace of the deployment.
            **kwargs: Further arguments of the call.

        Returns:
            The deployment.

        Raises:
            ApiException: For `missing`.
        """
        if name == "missing":
            raise ApiException(status=404)
        found = deployment("elixircloud/tesk-api:1.1.0")
        found.metadata.name = name
        return found

    with (
        patch(READ, side_effect=read),
        patch("kubernetes.client.AppsV1Api.list_namespaced_deployment") as listed,
    ):
        response = client.get("/deployment", headers=TOKEN)
    assert response.status_code == 200
    assert response.json == ["tesk-api"]
    listed.assert_not_called()


@pytest.mark.parametrize(
    "setting,value,tag,detail",
    [
        (
            "REFUSE_DOWNGRADES",
            "true",
            "1.0.0",
            "The tag isn't an upgrade of the deployment's; nothing changed.",
        ),
        (
            "PATCH_RELEASES_ONLY",
            "true",
            "1.2.0",
            "The tag isn't a patch release of the running version; nothing changed.",
        ),
        (
            "ALLOWED_TAGS",
            r"[0-9]+\.[0-9]+\.[0-9]+",
            "1.2.0rc1",
            "The sidecar's settings don't allow this tag; nothing changed.",
        ),
    ],
)
def test_rollout_policy_refusals(
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    value: str,
    tag: str,
    detail: str,
) -> None:
    """Test that notifications the rollout policy refuses get a 409 that says so."""
    monkeypatch.setenv(setting, value)
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")):
        response = client.put(URL, headers=TOKEN, json={**BODY, "tag": tag})
    assert response.status_code == 409
    assert response.mimetype == "application/problem+json"
    assert response.json["detail"] == detail
    cast(MagicMock, controllers._executor).submit.assert_not_called()


@pytest.mark.parametrize("setting", ["REFUSE_DOWNGRADES", "PATCH_RELEASES_ONLY"])
def test_waiting_delivery_refusal(
    client: Any, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """Test that a refusal because of a waiting delivery names that reason."""
    monkeypatch.setenv(setting, "true")
    with patch(READ, return_value=deployment("elixircloud/tesk-api:1.1.0")):
        waiting = client.put(URL, headers=TOKEN, json={**BODY, "tag": "1.1.5"})
        response = client.put(URL, headers=TOKEN, json={**BODY, "tag": "1.1.2"})
    assert waiting.status_code == 202
    assert response.status_code == 409
    assert response.json["detail"] == (
        "A delivery of another tag still waits for its image, and this tag isn't "
        "an upgrade of it; nothing changed."
    )
