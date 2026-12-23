import pytest
import requests

from artiform.client import ArtifactoryClient
from artiform.exceptions import ApiError, NotFoundError


@pytest.fixture
def client():
    return ArtifactoryClient("https://fake.example.com/", token="my-token")


class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None, content_type=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.ok = status_code < 400
        if content_type is None and json_data is not None:
            content_type = "application/json"
        self.headers = {"Content-Type": content_type} if content_type else {}
        self.content = b"x" if json_data is not None else b""

    def json(self):
        if self._json is None:
            raise requests.exceptions.JSONDecodeError("Expecting value", self.text, 0)
        return self._json


def test_transport_errors_are_wrapped_in_api_error(client, monkeypatch):
    def boom(*args, **kwargs):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(client.session, "request", boom)
    with pytest.raises(ApiError) as excinfo:
        client.get_project("team-x")
    assert not isinstance(excinfo.value, NotFoundError)
    assert "connection refused" in str(excinfo.value)


def test_404_raises_not_found(client, monkeypatch):
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(404, "nope"))
    assert client.get_project("team-x") is None
    with pytest.raises(NotFoundError):
        client.create_project({"project_key": "x"})


def test_get_repository_treats_400_as_not_found(client, monkeypatch):
    # The repositories endpoint answers 400 Bad Request for unknown keys.
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(400, "Bad Request"))
    assert client.get_repository("nope-local") is None


def test_create_repository_400_still_raises(client, monkeypatch):
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(400, "Bad Request"))
    with pytest.raises(ApiError):
        client.create_repository("key", {})


def test_http_error_raises_api_error_with_context(client, monkeypatch):
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(409, "conflict"))
    with pytest.raises(ApiError) as excinfo:
        client.create_project({"project_key": "x"})
    assert excinfo.value.status_code == 409
    assert "conflict" in str(excinfo.value)


def test_json_response_is_parsed(client, monkeypatch):
    monkeypatch.setattr(
        client.session,
        "request",
        lambda *a, **kw: FakeResponse(200, json_data={"version": "7.150.0"}),
    )
    assert client.version() == "7.150.0"


def test_vendor_json_content_type_is_parsed(client, monkeypatch):
    monkeypatch.setattr(
        client.session,
        "request",
        lambda *a, **kw: FakeResponse(
            200,
            json_data={"version": "7.150.0"},
            content_type="application/vnd.org.jfrog.artifactory.system.Version+json",
        ),
    )
    assert client.version() == "7.150.0"


def test_invalid_json_body_raises_api_error_naming_the_endpoint(client, monkeypatch):
    # A 2xx response with a JSON Content-Type but a non-JSON body must become
    # an ApiError that names the endpoint. requests' own JSONDecodeError is a
    # RequestException, which would skip the per-entity error isolation and
    # kill the whole run with only "Expecting value: line 1 column 1".
    response = FakeResponse(200, text="OK", content_type="application/json")
    response.content = b"OK"
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: response)
    with pytest.raises(ApiError) as excinfo:
        client.list_projects()
    assert "/access/api/v1/projects" in str(excinfo.value)
    assert "'OK'" in str(excinfo.value)


def test_write_with_non_json_body_and_json_content_type_succeeds(client, monkeypatch):
    # DELETE /cleanup/packages/policies/{key} answers 200 with Content-Type
    # application/json but a plain-text body ("... was deleted successfully.").
    # For writes the status code is the result, so this must not raise.
    response = FakeResponse(
        200,
        text="Package Cleanup Policy x was deleted successfully.",
        content_type="application/json",
    )
    response.content = response.text.encode()
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: response)
    client.delete_cleanup_policy("x")  # must not raise


def test_base_url_trailing_slash_is_stripped(client):
    assert client.base_url == "https://fake.example.com"


def test_token_is_sent_as_bearer_header(client):
    assert client.session.headers["Authorization"] == "Bearer my-token"
    assert client.session.auth is None


def test_xray_repo_config_endpoints(client, monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return FakeResponse(200, json_data={"repo_name": "x", "repo_config": {"retention_in_days": 90}})

    monkeypatch.setattr(client.session, "request", fake_request)
    assert client.get_xray_repo_config("team-x-docker-dev-local")["repo_config"] == {"retention_in_days": 90}
    client.set_xray_repo_config("team-x-docker-dev-local", {"repo_config": {"retention_in_days": 30}})
    assert calls == [
        ("GET", "https://fake.example.com/xray/api/v1/repos_config/team-x-docker-dev-local", None),
        (
            "PUT",
            "https://fake.example.com/xray/api/v1/repos_config",
            {"repo_name": "team-x-docker-dev-local", "repo_config": {"retention_in_days": 30}},
        ),
    ]


def test_xray_repo_config_404_means_unknown_to_xray(client, monkeypatch):
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(404, "not found"))
    assert client.get_xray_repo_config("team-x-docker-dev-local") is None


def test_xray_version_probe(client, monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        return FakeResponse(200, json_data={"xray_version": "3.140.0", "xray_revision": "1"})

    monkeypatch.setattr(client.session, "request", fake_request)
    assert client.xray_version() == "3.140.0"
    assert calls == [("GET", "https://fake.example.com/xray/api/v1/system/version")]
    monkeypatch.setattr(client.session, "request", lambda *a, **kw: FakeResponse(404, "not found"))
    with pytest.raises(NotFoundError):
        client.xray_version()


def test_oidc_endpoints(client, monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url.removeprefix("https://fake.example.com/access/api/v1"), kwargs.get("params")))
        return FakeResponse(200, json_data=[])

    monkeypatch.setattr(client.session, "request", fake_request)
    client.list_oidc_configurations()
    client.get_oidc_configuration("git lab")
    client.create_oidc_configuration({"name": "gitlab"})
    client.update_oidc_configuration("gitlab", {"name": "gitlab"})
    client.list_identity_mappings("gitlab", "team-x")
    client.create_identity_mapping("gitlab", "team-x", {"name": "build"})
    client.update_identity_mapping("gitlab", "team-x", "build", {"name": "build"})
    client.delete_identity_mapping("gitlab", "team-x", "build")
    assert calls == [
        ("GET", "/oidc", None),
        ("GET", "/oidc/git%20lab", None),
        ("POST", "/oidc", None),
        ("PUT", "/oidc/gitlab", None),
        # The documented spellings differ per endpoint.
        ("GET", "/oidc/gitlab/identity_mappings", {"project_key": "team-x"}),
        ("POST", "/oidc/gitlab/identity_mappings", {"projectKey": "team-x"}),
        ("PUT", "/oidc/gitlab/identity_mappings/build", {"projectKey": "team-x"}),
        ("DELETE", "/oidc/gitlab/identity_mappings/build", {"projectKey": "team-x"}),
    ]


def test_project_aware_sharing_endpoints(client, monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url.removeprefix("https://fake.example.com"), kwargs.get("params")))
        return FakeResponse(200, json_data={"repos": [{"repoKey": "shared-npm-remote"}]})

    monkeypatch.setattr(client.session, "request", fake_request)
    client.share_repository("shared-npm-remote", "team-x", False)
    client.share_repository("shared-npm-remote", "team-x", False, project_aware=True)
    client.share_repository_with_all("shared-npm-remote", True, project_aware=True)
    assert client.list_connectable_repositories("team-x", "shared-npm-remote") == ["shared-npm-remote"]
    share = "/access/api/v1/projects/_/share/repositories/shared-npm-remote"
    assert calls == [
        # A direct share keeps the flag that older versions understand.
        ("PUT", f"{share}/team-x", {"readOnly": "false"}),
        ("PUT", f"{share}/team-x", {"mode": "READ_WRITE_PROXIED"}),
        ("PUT", share, {"mode": "READ_ONLY_PROXIED"}),
        ("GET", "/artifactory/api/admin/projects/team-x/connectableRepos", {"keySearch": "shared-npm-remote"}),
    ]
