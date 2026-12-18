import logging

import pytest
import requests

from artiform.cli import EXIT_PROCESSING_ERROR, main
from artiform.client import ArtifactoryClient
from artiform.config import load_config, parse_config
from artiform.engine import Engine
from artiform.exceptions import ConfigError
from tests.unit.conftest import FakeClient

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


# -- groups -------------------------------------------------------------------------


def test_existing_group_gets_admin_privileges_and_a_second_run_has_no_changes(client, caplog):
    client.groups["platform-admins"] = {"name": "platform-admins", "realm": "ldap", "admin_privileges": False}
    platform = {"groups": {"platform-admins": {"admin_privileges": True}}}
    caplog.set_level(logging.INFO)
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert client.called("update_group") == [("update_group", "platform-admins", {"admin_privileges": True})]
    assert client.groups["platform-admins"] == {"name": "platform-admins", "realm": "ldap", "admin_privileges": True}
    assert "UPDATE platform/groups/platform-admins (admin_privileges: False -> True)" in caplog.text

    client.calls.clear()
    second = Engine(config(platform), client).run()
    assert second.changes == []
    assert not client.called("update_group")


def test_admin_privileges_can_be_taken_away(client):
    client.groups["platform-admins"] = {"name": "platform-admins", "admin_privileges": True}
    result = Engine(config({"groups": {"platform-admins": {"admin_privileges": False}}}), client, dry_run=True).run()

    assert details(result, "platform-admins") == "admin_privileges: True -> False"
    assert client.groups["platform-admins"]["admin_privileges"] is True


def test_a_setting_the_server_leaves_out_counts_as_off(client):
    client.groups["team-x-dev"] = {"name": "team-x-dev"}
    platform = {"groups": {"team-x-dev": {"admin_privileges": False, "description": ""}}}
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert not client.called("update_group")


def test_only_configured_group_settings_are_sent(client):
    client.groups["platform-admins"] = {"name": "platform-admins", "description": "keep", "auto_join": False}
    Engine(config({"groups": {"platform-admins": {"admin_privileges": True}}}), client).run()

    assert client.groups["platform-admins"] == {
        "name": "platform-admins",
        "description": "keep",
        "auto_join": False,
        "admin_privileges": True,
    }


def test_missing_group_is_imported_from_ldap_with_its_settings(client):
    platform = {"groups": {"platform-admins": {"import_from_ldap": "corp", "admin_privileges": True}}}
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert client.called("import_ldap_group") == [
        ("import_ldap_group", "platform-admins", "corp", {"admin_privileges": True})
    ]
    assert details(result, "platform-admins") == "admin_privileges: True"
    assert not client.called("update_group")


def test_group_imported_by_platform_is_only_assigned_by_the_project(client):
    platform = {"groups": {"team-x-dev": {"import_from_ldap": "corp", "admin_privileges": True}}}
    projects = {"team-x": {"members": {"groups": {"team-x-dev": {"import_from_ldap": "corp", "roles": ["Developer"]}}}}}
    result = Engine(config(platform, projects), client).run()

    assert not result.failed
    assert len(client.called("import_ldap_group")) == 1
    assert client.groups["team-x-dev"]["admin_privileges"] is True
    assert client.memberships[("team-x", "groups")] == {"team-x-dev": ["Developer"]}


@pytest.mark.parametrize("dry_run", [False, True])
def test_missing_group_without_ldap_import_fails_and_skips_the_projects(client, dry_run):
    platform = {"groups": {"ghost": {"admin_privileges": True}}}
    result = Engine(config(platform), client, dry_run=dry_run).run()

    assert result.failed
    assert "does not exist" in details(result, "ghost")
    assert client.projects == {}
    assert client.groups == {}


def test_group_update_sends_only_the_settings_that_differ(client):
    client.groups["platform-admins"] = {"name": "platform-admins", "admin_privileges": False, "auto_join": False}
    platform = {"groups": {"platform-admins": {"admin_privileges": True, "auto_join": False, "policy_viewer": False}}}
    Engine(config(platform), client).run()

    assert client.called("update_group") == [("update_group", "platform-admins", {"admin_privileges": True})]


def test_setting_the_server_accepts_but_ignores_fails_the_change(client):
    # An Artifactory older than the field: it is not stored and not returned.
    client.groups["sec-team"] = {"name": "sec-team"}
    client.ignored_group_settings = {"policy_manager"}
    result = Engine(config({"groups": {"sec-team": {"policy_manager": True}}}), client).run()

    assert result.failed
    assert "did not apply: policy_manager" in details(result, "sec-team")
    assert client.projects == {}


def test_import_that_drops_the_settings_is_followed_by_an_update(client):
    client.import_ignores_group_settings = True
    platform = {"groups": {"platform-admins": {"import_from_ldap": "corp", "admin_privileges": True}}}
    result = Engine(config(platform), client).run()

    assert not result.failed
    assert client.called("update_group") == [("update_group", "platform-admins", {"admin_privileges": True})]
    assert client.groups["platform-admins"]["admin_privileges"] is True


def test_project_filter_skips_groups(client):
    client.groups["platform-admins"] = {"name": "platform-admins"}
    platform = {"groups": {"platform-admins": {"admin_privileges": True}}}
    Engine(config(platform), client, only_projects=["team-x"]).run()

    assert not client.called("update_group")


@pytest.mark.parametrize(
    ("groups", "message"),
    [
        (["platform-admins"], "platform.groups must be a non-empty mapping"),
        ({}, "platform.groups must be a non-empty mapping"),
        ({"enforce": True}, "platform.groups does not support 'enforce'"),
        ({"Platform-Admins": {"admin_privileges": True}}, "group names must be lowercase"),
        ({"platform-admins": {}}, "must be a mapping with at least one setting"),
        ({"platform-admins": True}, "must be a mapping with at least one setting"),
        ({"platform-admins": {"admin": True}}, "Unknown keys at platform.groups.platform-admins: admin"),
        ({"platform-admins": {"enforce": True}}, "Unknown keys at platform.groups.platform-admins: enforce"),
        ({"platform-admins": {"admin_privileges": "true"}}, "admin_privileges must be true or false, got 'true'"),
        ({"platform-admins": {"auto_join": 1}}, "auto_join must be true or false"),
        ({"platform-admins": {"auto_join": True, "admin_privileges": True}}, "every new user would become"),
        ({"platform-admins": {"description": 1}}, "description must be a string"),
        ({"platform-admins": {"import_from_ldap": ""}}, "import_from_ldap must be the name"),
    ],
)
def test_invalid_platform_groups_rejected(groups, message):
    with pytest.raises(ConfigError, match=message):
        config({"groups": groups})


def test_admin_privileges_from_an_environment_variable_is_rejected(tmp_path, monkeypatch):
    # Substitution produces the string "false", which must not read as true.
    monkeypatch.setenv("IS_ADMIN", "false")
    path = tmp_path / "artiform.yml"
    path.write_text(
        "config_version: 1\nplatform:\n  groups:\n    platform-admins:\n      admin_privileges: $IS_ADMIN\n"
    )

    with pytest.raises(ConfigError, match="admin_privileges must be true or false"):
        load_config(path)


def test_groups_in_a_team_file_are_rejected(tmp_path):
    main_file = tmp_path / "artiform.yml"
    main_file.write_text("config_version: 1\ninclude_projects: projects/*.yml\n")
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects/team-x.yml").write_text(
        "projects:\n  team-x: {}\nplatform:\n  groups:\n    team-x-dev:\n      admin_privileges: true\n"
    )

    with pytest.raises(ConfigError, match="exactly one non-empty 'projects'"):
        load_config(main_file)


def test_team_file_cannot_set_group_settings_through_members(tmp_path):
    main_file = tmp_path / "artiform.yml"
    main_file.write_text("config_version: 1\ninclude_projects: projects/*.yml\n")
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects/team-x.yml").write_text(
        "projects:\n  team-x:\n    members:\n      groups:\n        team-x-dev:\n"
        "          roles: [Developer]\n          admin_privileges: true\n"
    )
    client = FakeClient()
    client.groups["team-x-dev"] = {"name": "team-x-dev"}

    result = Engine(load_config(main_file), client).run()

    assert result.failed
    assert "admin_privileges" not in client.groups["team-x-dev"]


def test_client_group_endpoints(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return Response({})

    monkeypatch.setattr(client.session, "request", fake_request)
    base = "https://fake.example.com/access/api/v2/groups"

    client.import_ldap_group("platform-admins", "corp")
    client.import_ldap_group("platform-admins", "corp", {"admin_privileges": True})
    client.update_group("platform admins", {"admin_privileges": False})

    assert calls == [
        ("POST", base, {"name": "platform-admins", "import_from_ldap_group_setting": "corp"}),
        (
            "POST",
            base,
            {"name": "platform-admins", "import_from_ldap_group_setting": "corp", "admin_privileges": True},
        ),
        ("PATCH", f"{base}/platform%20admins", {"admin_privileges": False}),
    ]


def test_client_group_name_is_encoded_when_read_like_when_written(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    urls = []
    monkeypatch.setattr(client.session, "request", lambda method, url, **kwargs: urls.append(url) or Response({}))

    client.get_group("admins#old")
    client.update_group("admins#old", {})

    assert urls == ["https://fake.example.com/access/api/v2/groups/admins%23old"] * 2


def test_patch_is_retried_on_a_transient_error():
    client = ArtifactoryClient("https://fake.example.com", token="my-token")

    assert "PATCH" in client.session.get_adapter("https://fake.example.com").max_retries.allowed_methods


# -- settings -----------------------------------------------------------------------

SETTINGS = {"file_upload_max_size_mb": 250, "trashcan_config": {"enabled": False, "retention_period_days": 30}}


def test_settings_are_applied_and_a_second_run_sends_nothing(client, caplog):
    caplog.set_level(logging.INFO)
    result = Engine(config({"settings": SETTINGS}), client).run()

    assert not result.failed
    assert client.called("patch_system_configuration") == [
        ("patch_system_configuration", {"fileUploadMaxSizeMb": 250}),
        ("patch_system_configuration", {"trashcanConfig": {"enabled": False}}),
        ("patch_system_configuration", {"trashcanConfig": {"retentionPeriodDays": 30}}),
    ]
    assert client.system_config["fileUploadMaxSizeMb"] == 250
    assert client.system_config["trashcanConfig"] == {
        "enabled": False,
        "allowPermDeletes": False,
        "retentionPeriodDays": 30,
    }
    assert "UPDATE platform/settings/file_upload_max_size_mb (100 -> 250)" in caplog.text
    assert "UPDATE platform/settings/trashcan_config.enabled (True -> False)" in caplog.text

    # The server counts every patch as a change, so an equal value must not be sent.
    revision = client.system_config["revision"]
    second = Engine(config({"settings": SETTINGS}), client).run()
    assert second.changes == []
    assert client.system_config["revision"] == revision


def test_only_the_setting_that_differs_is_sent(client):
    settings = {"file_upload_max_size_mb": 100, "trashcan_config": {"enabled": True, "retention_period_days": 7}}
    Engine(config({"settings": settings}), client).run()

    assert client.called("patch_system_configuration") == [
        ("patch_system_configuration", {"trashcanConfig": {"retentionPeriodDays": 7}})
    ]
    assert client.system_config["offlineMode"] is False


def test_settings_dry_run_plans_and_writes_nothing(client):
    result = Engine(config({"settings": SETTINGS}), client, dry_run=True).run()

    assert not result.failed
    assert details(result, "trashcan_config.retention_period_days") == "14 -> 30"
    assert not client.called("patch_system_configuration")


@pytest.mark.parametrize("dry_run", [False, True])
def test_setting_unknown_to_the_server_fails_and_skips_the_projects(client, dry_run):
    # An Artifactory whose configuration does not have the setting.
    del client.system_config["fileUploadMaxSizeMb"]
    result = Engine(config({"settings": {"file_upload_max_size_mb": 250}}), client, dry_run=dry_run).run()

    assert result.failed
    assert "does not have this setting" in details(result, "file_upload_max_size_mb")
    assert not client.called("patch_system_configuration")
    assert client.projects == {}


@pytest.mark.parametrize("document", ["<html><body>login</body></html>", {"not": "text"}])
def test_document_that_is_not_the_configuration_fails_the_platform(client, monkeypatch, document):
    monkeypatch.setattr(client, "get_system_configuration", lambda: document)
    result = Engine(config({"settings": SETTINGS}), client, dry_run=True).run()

    assert result.failed
    assert result.changes == []
    assert client.projects == {}


def test_non_string_key_is_a_config_error():
    with pytest.raises(ConfigError, match="Unknown keys at platform.settings: 1"):
        config({"settings": {1: 2}})


def test_configuration_that_is_not_xml_fails_the_platform(client, monkeypatch):
    monkeypatch.setattr(client, "get_system_configuration", lambda: "<html>login")
    result = Engine(config({"settings": SETTINGS}), client).run()

    assert result.failed
    assert any("not valid XML" in error for error in result.errors)
    assert client.projects == {}


def test_project_filter_skips_settings(client):
    Engine(config({"settings": SETTINGS}), client, only_projects=["team-x"]).run()

    assert not client.called("get_system_configuration")


def test_no_settings_key_does_not_read_the_configuration(client):
    Engine(config(EXAMPLE), client).run()

    assert not client.called("get_system_configuration")


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ([], "platform.settings must be a non-empty mapping"),
        ({}, "platform.settings must be a non-empty mapping"),
        ({"offline_mode": True}, "Unknown keys at platform.settings: offline_mode"),
        ({"enforce": True}, "Unknown keys at platform.settings: enforce"),
        ({"backups": {}}, "Unknown keys at platform.settings: backups"),
        ({"file_upload_max_size_mb": "250"}, "file_upload_max_size_mb must be a whole number of 0 or more"),
        ({"file_upload_max_size_mb": -5}, "file_upload_max_size_mb must be a whole number of 0 or more"),
        ({"file_upload_max_size_mb": 2.5}, "file_upload_max_size_mb must be a whole number of 0 or more"),
        ({"file_upload_max_size_mb": True}, "file_upload_max_size_mb must be a whole number of 0 or more"),
        ({"trashcan_config": True}, "platform.settings.trashcan_config must be a non-empty mapping"),
        ({"trashcan_config": {}}, "platform.settings.trashcan_config must be a non-empty mapping"),
        ({"trashcan_config": {"allow_perm_deletes": True}}, "Unknown keys at platform.settings.trashcan_config"),
        ({"trashcan_config": {"enabled": "false"}}, "trashcan_config.enabled must be true or false, got 'false'"),
        ({"trashcan_config": {"enabled": 0}}, "trashcan_config.enabled must be true or false"),
        ({"trashcan_config": {"retention_period_days": -1}}, "retention_period_days must be a whole number"),
    ],
)
def test_invalid_platform_settings_rejected(settings, message):
    with pytest.raises(ConfigError, match=message):
        config({"settings": settings})


def test_client_system_configuration_endpoints(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    calls = []

    class Xml(Response):
        text = "<config/>"
        headers = {"Content-Type": "application/xml"}
        encoding = None

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data"), kwargs.get("headers"), kwargs.get("json")))
        return Xml(None)

    monkeypatch.setattr(client.session, "request", fake_request)
    url = "https://fake.example.com/artifactory/api/system/configuration"

    assert client.get_system_configuration() == "<config/>"
    client.patch_system_configuration({"trashcanConfig": {"enabled": False}})

    assert calls == [
        ("GET", url, None, None, None),
        ("PATCH", url, "trashcanConfig:\n  enabled: false\n", {"Content-Type": "application/yaml"}, None),
    ]


def test_xml_without_charset_is_read_as_utf8(monkeypatch):
    client = ArtifactoryClient("https://fake.example.com", token="my-token")
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/xml"
    response._content = "<config><d>na\u00efve</d></config>".encode()
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: response)

    assert client.get_system_configuration() == "<config><d>na\u00efve</d></config>"
    assert response.encoding == "utf-8"


# -- OIDC integrations ------------------------------------------------------------

OIDC = {
    "gitlab": {"issuer_url": "https://gitlab.example.com", "audience": "artifactory"},
    "jenkins": {"issuer_url": "https://jenkins.example.com/oidc", "description": "Jenkins"},
}


def test_oidc_integrations_are_created_as_generic_and_a_second_run_has_no_changes(client):
    result = Engine(config({"oidc": OIDC}), client).run()

    assert not result.failed
    assert changes(result)[:2] == [("oidc", "create", "gitlab"), ("oidc", "create", "jenkins")]
    assert client.oidc["gitlab"] == {
        "name": "gitlab",
        "provider_type": "Generic OpenID Connect",
        "issuer_url": "https://gitlab.example.com",
        "audience": "artifactory",
    }
    assert details(result, "gitlab") == "issuer_url: 'https://gitlab.example.com'; audience: 'artifactory'"

    assert changes(Engine(config({"oidc": OIDC}), client).run()) == []


def test_oidc_update_changes_only_configured_fields(client):
    client.oidc["github"] = {
        "name": "github",
        "provider_type": "GitHub",
        "issuer_url": "https://token.actions.githubusercontent.com",
        "organization": "example",
    }

    result = Engine(config({"oidc": {"github": {"description": "Actions"}}}), client).run()

    assert not result.failed
    assert details(result, "github") == "description: '' -> 'Actions'"
    assert client.oidc["github"] == {
        "name": "github",
        "provider_type": "GitHub",
        "issuer_url": "https://token.actions.githubusercontent.com",
        "organization": "example",
        "description": "Actions",
    }


@pytest.mark.parametrize("dry_run", [False, True])
def test_new_oidc_integration_without_issuer_url_fails_and_skips_the_projects(client, dry_run):
    result = Engine(config({"oidc": {"gitlab": {"description": "x"}}}), client, dry_run=dry_run).run()

    assert result.failed
    assert "needs 'issuer_url'" in details(result, "gitlab")
    assert client.oidc == {}
    assert client.projects == {}


def test_oidc_dry_run_writes_nothing(client):
    result = Engine(config({"oidc": OIDC}), client, dry_run=True).run()

    assert not result.failed
    assert client.oidc == {}


def test_identity_mappings_use_an_integration_created_in_the_same_run(client):
    mappings = {"gitlab": {"build": {"claims": {"project_path": "team-x/app"}, "roles": ["Developer"]}}}

    result = Engine(config({"oidc": OIDC}, {"team-x": {"identity_mappings": mappings}}), client).run()

    assert not result.failed
    assert client.identity_mappings["gitlab"]["build"]["project_key"] == "team-x"


@pytest.mark.parametrize(
    ("oidc", "message"),
    [
        ({}, "non-empty mapping"),
        ({"enforce": True}, "does not support 'enforce'"),
        ({"git/lab": {"issuer_url": "https://x"}}, "without '/'"),
        ({"gitlab": {}}, "at least one setting"),
        ({"gitlab": {"issuer": "https://x"}}, "Unknown keys"),
        ({"gitlab": {"issuer_url": ""}}, "issuer_url must be a non-empty string"),
        ({"gitlab": {"provider_type": "GitHub"}}, "Unknown keys"),
        ({"gitlab": {"description": None}}, "description must be a string"),
    ],
)
def test_invalid_oidc_rejected(oidc, message):
    with pytest.raises(ConfigError, match=message):
        config({"oidc": oidc})
