import logging

import pytest

from artiform.cli import EXIT_PROCESSING_ERROR, main
from artiform.client import ArtifactoryClient
from artiform.config import load_config, parse_config
from artiform.engine import Engine
from artiform.exceptions import ConfigError

EXAMPLE = {
    "environments": ["EXTERNAL"],
    "roles": {
        "Developer": {"environments": ["DEV", "EXTERNAL"]},
        "Remote Cache User": {
            "description": "Read and cache through shared remotes",
            "environments": ["EXTERNAL"],
            "actions": ["READ_REPOSITORY", "DEPLOY_CACHE_REPOSITORY"],
        },
    },
}
WRITES = ("create_environment", "create_role", "update_role", "create_project", "create_repository")


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("ARTIFACTORY_URL", "https://artifactory.example.com")
    monkeypatch.setenv("ARTIFACTORY_TOKEN", "my-access-token")


def config(platform=None, projects=None):
    raw = {"config_version": 1, "projects": projects if projects is not None else {"team-x": {}}}
    if platform is not None:
        raw["platform"] = platform
    return parse_config(raw)


def changes(result):
    return [(c.section, c.action, c.entity) for c in result.changes if not c.error]


def details(result, entity):
    (change,) = [c for c in result.changes if c.entity == entity]
    return change.details


def writes(client):
    return [call for call in client.calls if call[0] in WRITES]


# -- convergence ------------------------------------------------------------------


def test_empty_instance_converges_in_one_run_and_second_run_has_no_changes(client):
    result = Engine(config(EXAMPLE), client).run()

    assert not result.failed
    assert changes(result) == [
        ("environments", "create", "EXTERNAL"),
        ("roles", "update", "Developer"),
        ("roles", "create", "Remote Cache User"),
        ("project", "create", "team-x"),
    ]
    assert client.environments == ["DEV", "PROD", "EXTERNAL"]
    assert client.roles["Developer"]["environments"] == ["DEV", "EXTERNAL"]
    assert client.roles["Remote Cache User"] == {
        "name": "Remote Cache User",
        "type": "CUSTOM_GLOBAL",
        "description": "Read and cache through shared remotes",
        "environments": ["EXTERNAL"],
        "actions": ["READ_REPOSITORY", "DEPLOY_CACHE_REPOSITORY"],
    }

    client.calls.clear()
    second = Engine(config(EXAMPLE), client).run()

    assert not second.failed
    assert second.changes == []
    assert writes(client) == []


def test_platform_runs_before_the_projects(client):
    Engine(config(EXAMPLE), client).run()

    names = [call[0] for call in writes(client)]
    assert names == ["create_environment", "update_role", "create_role", "create_project"]


def test_dry_run_plans_everything_and_writes_nothing(client):
    # Both roles use EXTERNAL, which only this run would create.
    result = Engine(config(EXAMPLE), client, dry_run=True).run()

    assert not result.failed
    assert changes(result) == [
        ("environments", "create", "EXTERNAL"),
        ("roles", "update", "Developer"),
        ("roles", "create", "Remote Cache User"),
        ("project", "create", "team-x"),
    ]
    assert writes(client) == []
    assert client.environments == ["DEV", "PROD"]
    assert "Remote Cache User" not in client.roles


def test_no_platform_key_makes_no_extra_calls_and_logs_nothing(client, caplog):
    caplog.set_level(logging.INFO)
    result = Engine(config(), client).run()

    assert not result.failed
    assert not client.called("list_environments")
    assert not client.called("get_role")
    assert "platform" not in caplog.text.lower()


# -- comparison and updates -------------------------------------------------------


def test_updating_a_predefined_role_keeps_its_unmanaged_fields(client):
    before = dict(client.roles["Developer"])
    Engine(config({"roles": {"Developer": {"environments": ["DEV", "PROD"]}}}), client).run()

    ((_, name, payload),) = client.called("update_role")
    assert name == "Developer"
    assert payload == {**before, "environments": ["DEV", "PROD"]}
    assert client.roles["Developer"]["actions"] == before["actions"]
    assert client.roles["Developer"]["description"] == "Developer Role"


def test_added_and_removed_environment_and_action_are_named_in_the_details(client, caplog):
    client.roles["Custom"] = {
        "name": "Custom",
        "type": "CUSTOM_GLOBAL",
        "environments": ["DEV"],
        "actions": ["READ_REPOSITORY", "DELETE_BUILD"],
    }
    platform = {"roles": {"Custom": {"environments": ["PROD"], "actions": ["READ_REPOSITORY", "READ_BUILD"]}}}
    caplog.set_level(logging.INFO)
    result = Engine(config(platform), client, dry_run=True).run()

    assert details(result, "Custom") == "environments: +PROD -DEV; actions: +READ_BUILD -DELETE_BUILD"
    assert "would update platform/roles/Custom (environments: +PROD -DEV; actions: +READ_BUILD -DELETE_BUILD)" in (
        caplog.text
    )


def test_details_are_not_truncated(client):
    actions = [f"ACTION_NUMBER_{n:02d}" for n in range(30)]
    client.roles["Custom"] = {"name": "Custom", "type": "CUSTOM_GLOBAL", "environments": ["DEV"], "actions": actions}
    platform = {"roles": {"Custom": {"actions": ["READ_REPOSITORY"]}}}
    result = Engine(config(platform), client, dry_run=True).run()

    assert all(f"-{action}" in details(result, "Custom") for action in actions)


def test_a_new_role_lists_its_environments_and_actions_in_the_details(client):
    result = Engine(config(EXAMPLE), client, dry_run=True).run()

    assert details(result, "Remote Cache User") == (
        "environments: +EXTERNAL; actions: +DEPLOY_CACHE_REPOSITORY +READ_REPOSITORY"
    )


def test_lists_are_compared_ignoring_order_and_environment_case(client):
    client.environments.append("External")
    client.roles["Custom"] = {
        "name": "Custom",
        "type": "CUSTOM_GLOBAL",
        "environments": ["DEV", "External"],
        "actions": ["READ_REPOSITORY", "READ_BUILD"],
    }
    platform = {
        "environments": ["EXTERNAL"],
        "roles": {"Custom": {"environments": ["external", "dev"], "actions": ["READ_BUILD", "READ_REPOSITORY"]}},
    }
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert writes(client) == [("create_project", {"project_key": "team-x", "display_name": "team-x"})]


def test_environments_are_sent_to_a_role_in_the_casing_of_the_server(client):
    # The server rejects a role environment in another casing.
    client.environments.append("External")
    platform = {"roles": {"Developer": {"environments": ["dev", "EXTERNAL"]}}}
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert client.roles["Developer"]["environments"] == ["DEV", "External"]


def test_role_is_found_ignoring_case_and_updated_under_its_server_name(client):
    result = Engine(config({"roles": {"developer": {"environments": ["DEV", "PROD"]}}}), client).run()

    assert not result.failed
    ((_, name, payload),) = client.called("update_role")
    assert name == payload["name"] == "Developer"


def test_unmanaged_roles_and_environments_are_left_alone(client):
    client.environments.append("STAGING")
    Engine(config({"environments": ["EXTERNAL"]}), client).run()

    assert "STAGING" in client.environments
    assert not client.called("get_role")


# -- failures ---------------------------------------------------------------------

PROJECTS = {"team-x": {"repositories": {"team-x-docker": {"type": "local", "package_type": "docker"}}}}


@pytest.mark.parametrize("dry_run", [False, True])
def test_platform_failure_leaves_projects_untouched_and_fails_the_run(client, caplog, dry_run):
    client.projects["stale"] = {"project_key": "stale", "display_name": "stale"}
    raw = {
        "config_version": 1,
        "enforce_projects": True,
        "projects": PROJECTS,
        "platform": {"environments": ["EXTERNAL"], "roles": {"Developer": {"environments": ["NOPE"]}}},
    }
    caplog.set_level(logging.INFO)
    result = Engine(parse_config(raw), client, dry_run=dry_run).run()

    assert result.failed
    assert set(client.projects) == {"stale"}
    assert client.repos == {}
    assert all(c.section in ("environments", "roles") for c in result.changes)
    # The summary is still logged.
    assert "Done: 1 change(s)" in caplog.text
    assert "failed: update roles/Developer" in caplog.text


def test_rejected_api_call_fails_the_platform_and_skips_the_projects(client):
    # Viewer is a role whose actions the server refuses to change.
    result = Engine(config({"roles": {"Viewer": {"actions": ["READ_REPOSITORY"]}}}, PROJECTS), client).run()

    assert result.failed
    assert client.projects == {}
    assert client.roles["Viewer"]["actions"] == ["READ_REPOSITORY", "READ_BUILD"]


def test_cli_exits_2_on_platform_failure(tmp_path, monkeypatch, client):
    path = tmp_path / "artiform.yml"
    path.write_text(
        "config_version: 1\nplatform:\n  roles:\n    New Role:\n      environments: [DEV]\nprojects:\n  team-x: {}\n"
    )
    monkeypatch.setattr("artiform.cli.ArtifactoryClient", lambda **kwargs: client)

    assert main(["-c", str(path)]) == EXIT_PROCESSING_ERROR
    assert client.projects == {}


def test_project_filter_skips_platform(client, caplog):
    result = Engine(config(EXAMPLE), client, only_projects=["team-x"]).run()

    assert not result.failed
    assert changes(result) == [("project", "create", "team-x")]
    assert client.environments == ["DEV", "PROD"]
    assert not client.called("list_environments")
    assert "Skipping platform" in caplog.text


@pytest.mark.parametrize("dry_run", [False, True])
def test_role_with_unknown_environment_fails(client, dry_run):
    platform = {"roles": {"Developer": {"environments": ["DEV", "NOPE"]}}}
    result = Engine(config(platform), client, dry_run=dry_run).run()

    assert result.failed
    assert "NOPE" in details(result, "Developer")
    assert writes(client) == []


@pytest.mark.parametrize("spec", [{"environments": ["DEV"]}, {"actions": ["READ_REPOSITORY"]}, {"description": "x"}])
@pytest.mark.parametrize("dry_run", [False, True])
def test_new_role_without_environments_or_actions_fails(client, spec, dry_run):
    result = Engine(config({"roles": {"New Role": spec}}), client, dry_run=dry_run).run()

    assert result.failed
    assert "a new role needs" in details(result, "New Role")
    assert writes(client) == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_change_to_the_admin_role_fails(client, dry_run):
    platform = {"roles": {"Project Admin": {"actions": ["READ_REPOSITORY"]}}}
    result = Engine(config(platform), client, dry_run=dry_run).run()

    assert result.failed
    assert "type ADMIN" in details(result, "Project Admin")
    assert writes(client) == []


def test_admin_role_that_matches_the_config_is_not_a_failure(client):
    platform = {"roles": {"Project Admin": {"environments": ["DEV", "PROD"]}}}
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert not client.called("update_role")


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("environments", "fails"), [(["DEV", "PROD", "EXTERNAL"], False), (["DEV", "PROD"], True)])
def test_admin_role_counts_an_environment_of_this_run_in_dry_run_like_in_apply(client, dry_run, environments, fails):
    # The server adds a new environment to Project Admin by itself.
    platform = {"environments": ["EXTERNAL"], "roles": {"Project Admin": {"environments": environments}}}
    result = Engine(config(platform), client, dry_run=dry_run).run()

    assert result.failed is fails
    assert not client.called("update_role")


def test_empty_description_equals_no_description(client):
    client.roles["Custom"] = {"name": "Custom", "type": "CUSTOM_GLOBAL", "environments": ["DEV"], "actions": []}
    result = Engine(config({"roles": {"Custom": {"description": ""}}}), client).run()

    assert not result.failed
    assert not client.called("update_role")


# -- config validation --------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "message"),
    [
        (["EXTERNAL"], "'platform' must be a mapping"),
        ({"environment": ["EXTERNAL"]}, "Unknown keys at platform: environment"),
        ({"enforce": True}, "platform does not support 'enforce'"),
        ({"roles": {"enforce": True}}, "platform.roles does not support 'enforce'"),
        ({"environments": ["EXTERNAL", "enforce"]}, "platform.environments does not support 'enforce'"),
        ({"roles": {"Developer": {"enforce": True}}}, "Unknown keys at platform.roles.Developer: enforce"),
        ({"roles": {"Developer": {"environment": ["DEV"]}}}, "Unknown keys at platform.roles.Developer"),
        ({"roles": {"Developer": ["DEV"]}}, "platform.roles.Developer must be a mapping"),
        ({"roles": ["Developer"]}, "platform.roles must be a non-empty mapping"),
        ({"roles": {"Developer": {}, "developer": {}}}, "the same role"),
        ({"roles": {"Developer": {"description": 1}}}, "description must be a string"),
        ({"environments": "EXTERNAL"}, "platform.environments must be a non-empty list of strings"),
        ({"environments": []}, "platform.environments must be a non-empty list of strings"),
        ({"environments": ["EXTERNAL", 1]}, "platform.environments must be a non-empty list of strings"),
        ({"environments": ["A" * 33]}, "longer than 32 characters"),
        ({"environments": ["EXTERNAL", "external"]}, "the same environment"),
        ({"environments": ["WITH SPACE"]}, "must start with a letter"),
        ({"roles": {"Developer": {"environments": []}}}, "platform.roles.Developer.environments must be a non-empty"),
        ({"roles": {"Developer": {"environments": ["DEV", "dev"]}}}, "the same environment"),
        ({"roles": {"Developer": {"environments": ["A" * 33]}}}, "longer than 32 characters"),
        ({"roles": {"Developer": {"actions": []}}}, "platform.roles.Developer.actions must be a non-empty"),
        ({"roles": {"Developer": {"actions": "READ_REPOSITORY"}}}, "platform.roles.Developer.actions must be"),
    ],
)
def test_invalid_platform_config_rejected(platform, message):
    with pytest.raises(ConfigError, match=message):
        config(platform)


def test_environment_name_of_32_characters_is_accepted():
    assert config({"environments": ["A" * 32]}).platform == {"environments": ["A" * 32]}


def test_action_names_are_passed_through_unchecked(client):
    platform = {"roles": {"New Role": {"environments": ["DEV"], "actions": ["SOME_FUTURE_ACTION"]}}}
    Engine(config(platform), client).run()

    assert client.roles["New Role"]["actions"] == ["SOME_FUTURE_ACTION"]


def test_platform_is_only_allowed_in_the_main_file(tmp_path):
    main_file = tmp_path / "artiform.yml"
    main_file.write_text("config_version: 1\ninclude_projects: projects/*.yml\n")
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects/team-x.yml").write_text("projects:\n  team-x: {}\nplatform:\n  environments: [EXTERNAL]\n")

    with pytest.raises(ConfigError, match="exactly one non-empty 'projects'"):
        load_config(main_file)


def test_platform_in_the_main_file_is_loaded_next_to_included_projects(tmp_path):
    main_file = tmp_path / "artiform.yml"
    main_file.write_text("config_version: 1\ninclude_projects: projects/*.yml\nplatform:\n  environments: [EXTERNAL]\n")
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects/team-x.yml").write_text("projects:\n  team-x: {}\n")

    assert load_config(main_file).platform == {"environments": ["EXTERNAL"]}


# -- client -------------------------------------------------------------------------


class Response:
    status_code = 200
    ok = True
    text = ""
    content = b"x"
    headers = {"Content-Type": "application/json"}

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def test_client_environment_and_role_endpoints(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    calls = []
    role = {"name": "Remote Cache User", "type": "CUSTOM_GLOBAL", "environments": ["EXTERNAL"], "actions": []}

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return Response([{"name": "DEV"}, {"name": "External"}] if url.endswith("/environments") else role)

    monkeypatch.setattr(client.session, "request", fake_request)
    base = "https://fake.example.com/access/api/v1"

    assert client.list_environments() == ["DEV", "External"]
    client.create_environment("EXTERNAL")
    assert client.get_role("Remote Cache User") == role
    client.create_role(role)
    client.update_role("Remote Cache User", role)
    client.get_role("a/b?c")

    assert calls == [
        ("GET", f"{base}/environments", None),
        ("POST", f"{base}/environments", {"name": "EXTERNAL"}),
        ("GET", f"{base}/roles/Remote%20Cache%20User", None),
        ("POST", f"{base}/roles", role),
        ("PUT", f"{base}/roles/Remote%20Cache%20User", role),
        ("GET", f"{base}/roles/a%2Fb%3Fc", None),
    ]


def test_client_unknown_role_is_none(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    response = Response(None)
    response.status_code, response.ok, response.text = 404, False, "Role Nope not found"
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: response)

    assert client.get_role("Nope") is None
