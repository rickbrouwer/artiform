import pytest

from artiform.config import parse_config
from artiform.exceptions import ApiError, ConfigError
from artiform.processors.identity_mappings import IdentityMappingsProcessor

BUILD = {"priority": 2, "claims": {"project_path": "team-x/app"}, "roles": ["Developer"]}
PROMOTE = {
    "description": "Protected refs only",
    "priority": 1,
    "claims": {"project_path": "team-x/app", "ref_protected": "true"},
    "roles": ["Release Manager", "Developer"],
    "username": "team-x-ci",
    "expires_in": 300,
}
CFG = {"gitlab": {"build": BUILD, "promote": PROMOTE}}


@pytest.fixture
def processor(client):
    return IdentityMappingsProcessor(client)


@pytest.fixture(autouse=True)
def instance(client, monkeypatch):
    monkeypatch.setenv("ARTIFACTORY_URL", "https://artifactory.example.com")
    monkeypatch.setenv("ARTIFACTORY_TOKEN", "my-access-token")
    client.projects["team-x"] = {"project_key": "team-x"}
    client.oidc["gitlab"] = {"name": "gitlab", "issuer_url": "https://gitlab.example.com"}
    client.oidc["jenkins"] = {"name": "jenkins", "issuer_url": "https://jenkins.example.com/oidc"}


def parse(section):
    raw = {"config_version": 1, "projects": {"team-x": {"identity_mappings": section}}}
    return parse_config(raw).projects["team-x"].sections["identity_mappings"]


def writes(client):
    return [call for call in client.calls if "identity_mapping" in call[0]]


def test_mappings_are_created_with_a_project_roles_scope(client, processor):
    changes = processor.process("team-x", parse(CFG), dry_run=False)

    assert [(c.action, c.entity, c.error) for c in changes] == [
        ("create", "gitlab/build", False),
        ("create", "gitlab/promote", False),
    ]
    assert client.called("create_identity_mapping") == [
        (
            "create_identity_mapping",
            "gitlab",
            "team-x",
            {
                "name": "build",
                "claims": {"project_path": "team-x/app"},
                "token_spec": {"scope": 'applied-permissions/roles:team-x:"Developer"'},
                "priority": 2,
            },
        ),
        (
            "create_identity_mapping",
            "gitlab",
            "team-x",
            {
                "name": "promote",
                "claims": {"project_path": "team-x/app", "ref_protected": "true"},
                "token_spec": {
                    "scope": 'applied-permissions/roles:team-x:"Developer","Release Manager"',
                    "username": "team-x-ci",
                    "expires_in": 300,
                },
                "description": "Protected refs only",
                "priority": 1,
            },
        ),
    ]
    # What is granted is visible in the plan.
    assert changes[0].details == "roles: ['Developer']; claims: {'project_path': 'team-x/app'}"


def test_second_run_has_no_changes(client, processor):
    processor.process("team-x", parse(CFG), dry_run=False)
    client.calls.clear()

    assert processor.process("team-x", parse(CFG), dry_run=False) == []
    assert writes(client) == []


def test_dry_run_plans_without_writing(client, processor):
    changes = processor.process("team-x", parse(CFG), dry_run=True)

    assert [(c.action, c.entity) for c in changes] == [("create", "gitlab/build"), ("create", "gitlab/promote")]
    assert writes(client) == []


def test_dry_run_with_an_integration_that_does_not_exist_yet(client, processor):
    del client.oidc["gitlab"]

    changes = processor.process("team-x", parse(CFG), dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", False), ("create", False)]


def test_missing_integration_fails_the_mapping_on_apply(client, processor):
    del client.oidc["gitlab"]

    changes = processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("create", True)]


def test_update_replaces_claims_and_keeps_unmanaged_fields(client, processor):
    processor.process("team-x", parse({"gitlab": {"promote": PROMOTE}}), dry_run=False)
    changed = {"claims": {"project_path": "team-x/other"}, "roles": ["Release Manager"]}

    changes = processor.process("team-x", parse({"gitlab": {"promote": changed}}), dry_run=False)

    assert [(c.action, c.entity) for c in changes] == [("update", "gitlab/promote")]
    assert changes[0].details == (
        "claims: {'project_path': 'team-x/app', 'ref_protected': 'true'} -> {'project_path': 'team-x/other'}; "
        "roles: ['Developer', 'Release Manager'] -> ['Release Manager']"
    )
    stored = client.identity_mappings["gitlab"]["promote"]
    # ref_protected is gone: a claim removed from the config must not linger.
    assert stored["claims"] == {"project_path": "team-x/other"}
    assert stored["token_spec"] == {
        "scope": 'applied-permissions/roles:team-x:"Release Manager"',
        "username": "team-x-ci",
        "expires_in": 300,
    }
    assert stored["priority"] == 1
    assert stored["description"] == "Protected refs only"


@pytest.mark.parametrize(
    "scope",
    [
        'applied-permissions/roles:team-x:"Release Manager","Developer"',
        "applied-permissions/roles:team-x:Developer,Release Manager",
        'applied-permissions/roles:team-x:Developer, "Release Manager"',
    ],
)
def test_scope_spellings_of_the_same_roles_are_equal(client, processor, scope):
    processor.process("team-x", parse({"gitlab": {"promote": PROMOTE}}), dry_run=False)
    client.identity_mappings["gitlab"]["promote"]["token_spec"]["scope"] = scope

    assert processor.process("team-x", parse({"gitlab": {"promote": PROMOTE}}), dry_run=False) == []


def test_enforce_deletes_only_mappings_of_this_project(client, processor):
    processor.process("team-x", parse(CFG), dry_run=False)
    # In an integration the config no longer mentions.
    client.identity_mappings["jenkins"] = {
        "stale": {"name": "stale", "project_key": "team-x", "claims": {"sub": "x"}, "token_spec": {}},
        "global": {"name": "global", "claims": {"sub": "x"}, "token_spec": {"scope": "applied-permissions/user"}},
        "other": {"name": "other", "project_key": "team-y", "claims": {"sub": "x"}, "token_spec": {}},
    }

    changes = processor.process("team-x", parse({"enforce": True, "gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.entity) for c in changes] == [("delete", "gitlab/promote"), ("delete", "jenkins/stale")]
    assert set(client.identity_mappings["gitlab"]) == {"build"}
    assert set(client.identity_mappings["jenkins"]) == {"global", "other"}


def test_without_enforce_nothing_is_deleted(client, processor):
    processor.process("team-x", parse(CFG), dry_run=False)

    assert processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False) == []
    assert set(client.identity_mappings["gitlab"]) == {"build", "promote"}


def test_enforce_is_safe_when_the_server_ignores_the_project_filter(client, processor, monkeypatch):
    client.identity_mappings["gitlab"] = {
        "global": {"name": "global", "claims": {"sub": "x"}, "token_spec": {}},
        "other": {"name": "other", "project_key": "team-y", "claims": {"sub": "x"}, "token_spec": {}},
    }
    monkeypatch.setattr(
        client, "list_identity_mappings", lambda provider, project_key: list(client._mappings(provider).values())
    )

    processor.process("team-x", parse({"enforce": True, "gitlab": {"build": BUILD}}), dry_run=False)

    assert set(client.identity_mappings["gitlab"]) == {"global", "other", "build"}


def test_mapping_that_was_created_global_fails(client, processor):
    client.identity_mappings_created_global = True

    changes = processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert "not in the scope of project 'team-x'; it was removed again" in changes[0].details
    # Not left behind: it would hand out tokens while no run can see it.
    assert client.identity_mappings["gitlab"] == {}


def test_mapping_created_global_that_cannot_be_removed_asks_for_manual_cleanup(client, processor, monkeypatch):
    client.identity_mappings_created_global = True

    def refuse(*args):
        raise ApiError(403, "forbidden")

    monkeypatch.setattr(client, "delete_identity_mapping", refuse)

    changes = processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert "remove it by hand" in changes[0].details


def test_scope_of_another_project_is_rewritten(client, processor):
    processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)
    stored = client.identity_mappings["gitlab"]["build"]
    stored["token_spec"]["scope"] = 'applied-permissions/roles:team-y:"Developer"'

    changes = processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.details) for c in changes] == [("update", "roles: [] -> ['Developer']")]
    assert client.identity_mappings["gitlab"]["build"]["token_spec"]["scope"] == (
        'applied-permissions/roles:team-x:"Developer"'
    )


def test_same_mapping_name_in_another_project_is_not_taken_over(client, processor):
    client.identity_mappings["gitlab"] = {
        "build": {"name": "build", "project_key": "team-y", "claims": {"sub": "y"}, "token_spec": {}}
    }

    changes = processor.process("team-x", parse({"gitlab": {"build": BUILD}}), dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert client.identity_mappings["gitlab"]["build"]["project_key"] == "team-y"


# -- config validation ----------------------------------------------------------


@pytest.mark.parametrize(
    ("section", "message"),
    [
        (["gitlab"], "must be a mapping"),
        ({"gitlab": {}}, "non-empty mapping of mapping name"),
        ({"git/lab": {"build": BUILD}}, "without '/'"),
        ({"gitlab": {"a/b": BUILD}}, "without '/'"),
        ({"gitlab": {"build": {**BUILD, "scope": "applied-permissions/admin"}}}, "Unknown keys"),
        ({"gitlab": {"build": {"roles": ["Developer"]}}}, "claims must be a non-empty mapping"),
        ({"gitlab": {"build": {**BUILD, "claims": {}}}}, "claims must be a non-empty mapping"),
        ({"gitlab": {"build": {**BUILD, "claims": {"namespace_path": None}}}}, "claims.namespace_path has no value"),
        ({"gitlab": {"build": {**BUILD, "claims": {"namespace_path": ""}}}}, "claims.namespace_path has no value"),
        ({"gitlab": {"build": {"claims": {"sub": "x"}}}}, "roles must be a non-empty list"),
        ({"gitlab": {"build": {**BUILD, "roles": []}}}, "roles must be a non-empty list"),
        ({"gitlab": {"build": {**BUILD, "roles": ['Developer","Project Admin']}}}, "must not contain"),
        ({"gitlab": {"build": {**BUILD, "roles": ["Developer,Project Admin"]}}}, "must not contain"),
        ({"gitlab": {"build": {**BUILD, "priority": 0}}}, "priority must be a whole number"),
        ({"gitlab": {"build": {**BUILD, "priority": "1"}}}, "priority must be a whole number"),
        ({"gitlab": {"build": {**BUILD, "expires_in": True}}}, "expires_in must be a whole number"),
        ({"gitlab": {"build": {**BUILD, "username": ""}}}, "username must be a non-empty string"),
        ({"gitlab": {"build": {**BUILD, "description": 1}}}, "description must be a string"),
    ],
)
def test_invalid_identity_mappings_rejected(section, message):
    with pytest.raises(ConfigError, match=message):
        parse(section)


def test_enforce_without_mappings_is_rejected(processor):
    with pytest.raises(ConfigError, match="would delete everything"):
        processor.process("team-x", parse({"enforce": True}), dry_run=False)
