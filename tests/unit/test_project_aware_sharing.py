import pytest

from artiform.client import _share_params
from artiform.config import parse_config
from artiform.engine import Engine
from artiform.exceptions import ConfigError
from artiform.processors.repositories import RepositoriesProcessor

INTERNAL = "team-x-shared-npm-remote"


@pytest.fixture
def processor(client):
    return RepositoriesProcessor(client)


def shared_remote(**share):
    return {
        "type": "remote",
        "package_type": "npm",
        "url": "https://registry.npmjs.org",
        "share_with": share,
    }


def config(projects, defaults=None):
    return parse_config(
        {
            "config_version": 1,
            "artifactory": {"url": "https://fake.example.com", "token": "my-token"},
            "defaults": defaults or {},
            "projects": projects,
        }
    )


def two_projects(**share):
    return {
        "team-x": {},
        "shared": {"repositories": {"shared-npm-remote": shared_remote(**share)}},
    }


def existing_shared_remote(client, shares):
    client.repos["shared-npm-remote"] = {
        "key": "shared-npm-remote",
        "rclass": "remote",
        "packageType": "npm",
        "url": "https://registry.npmjs.org",
        "environments": ["DEV"],
        "projectKey": "shared",
    }
    client.repo_shares["shared-npm-remote"] = shares


def test_share_params_use_a_proxied_mode_only_when_project_aware():
    assert _share_params(True, False) == {"readOnly": "true"}
    assert _share_params(False, False) == {"readOnly": "false"}
    assert _share_params(True, True) == {"mode": "READ_ONLY_PROXIED"}
    assert _share_params(False, True) == {"mode": "READ_WRITE_PROXIED"}


def test_internal_remote_is_generated_in_each_target_project():
    cfg = config(two_projects(projects=["team-x"], project_aware=True))
    assert cfg.projects["team-x"].sections["repositories"] == {
        INTERNAL: {
            "type": "remote",
            "package_type": "npm",
            "project_scoped_read_upstream": True,
            "upstream_repo_key": "shared-npm-remote",
        }
    }
    assert INTERNAL not in cfg.projects["shared"].sections["repositories"]


def test_direct_share_generates_no_internal_remote():
    cfg = config(two_projects(projects=["team-x"]))
    assert "repositories" not in cfg.projects["team-x"].sections


def test_share_with_all_generates_for_every_other_project_in_the_config():
    projects = {**two_projects(all=True, project_aware=True), "team-y": {}}
    cfg = config(projects)
    assert list(cfg.projects["team-x"].sections["repositories"]) == [INTERNAL]
    assert list(cfg.projects["team-y"].sections["repositories"]) == ["team-y-shared-npm-remote"]
    assert list(cfg.projects["shared"].sections["repositories"]) == ["shared-npm-remote"]


def test_target_outside_the_config_gets_no_internal_remote():
    cfg = config(two_projects(projects=["team-x", "elsewhere"], project_aware=True))
    assert set(cfg.projects) == {"team-x", "shared"}
    assert list(cfg.projects["team-x"].sections["repositories"]) == [INTERNAL]


def test_explicit_repository_overrides_the_generated_internal_remote():
    projects = two_projects(projects=["team-x"], project_aware=True)
    projects["team-x"] = {"repositories": {INTERNAL: {"description": "npm via shared", "environments": ["PROD"]}}}
    spec = config(projects).projects["team-x"].sections["repositories"][INTERNAL]
    assert spec == {
        "type": "remote",
        "package_type": "npm",
        "project_scoped_read_upstream": True,
        "upstream_repo_key": "shared-npm-remote",
        "description": "npm via shared",
        "environments": ["PROD"],
    }


def test_generated_internal_remote_inherits_defaults_but_not_share_with():
    defaults = {"repository": {"xray_index": True, "share_with": {"projects": ["team-x"], "project_aware": True}}}
    projects = {
        "team-x": {},
        "shared": {
            "repositories": {"shared-npm-remote": {"type": "remote", "package_type": "npm", "url": "https://x"}}
        },
    }
    spec = config(projects, defaults).projects["team-x"].sections["repositories"][INTERNAL]
    assert spec["xray_index"] is True
    assert "share_with" not in spec


def test_malformed_share_with_is_left_to_the_processor(client, processor):
    cfg = config(two_projects(projects="team-x", project_aware=True))
    assert "repositories" not in cfg.projects["team-x"].sections
    with pytest.raises(ConfigError, match="list of project keys"):
        processor.process("shared", cfg.projects["shared"].sections["repositories"], dry_run=True)


def test_project_aware_must_be_a_boolean(client, processor):
    with pytest.raises(ConfigError, match="project_aware must be a boolean"):
        processor.process(
            "shared",
            {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware="true")},
            dry_run=True,
        )


def test_one_run_shares_project_aware_and_connects_the_target(client):
    # team-x is listed first, yet its internal remote needs shared's share.
    result = Engine(config(two_projects(projects=["team-x"], project_aware=True)), client).run()

    assert not result.failed, [c.details for c in result.changes if c.error]
    assert [c[1] for c in client.called("create_repository")] == ["shared-npm-remote", INTERNAL]
    assert client.repo_shares["shared-npm-remote"] == {
        "projects": {"team-x"},
        "all": False,
        "read_only": False,
        "project_aware": True,
    }
    internal = client.repos[INTERNAL]
    assert internal["projectScopedReadUpstream"] is True
    assert internal["upstreamRepoKey"] == "shared-npm-remote"
    assert internal["projectKey"] == "team-x"
    assert "url" not in internal

    client.calls.clear()
    again = Engine(config(two_projects(projects=["team-x"], project_aware=True)), client).run()
    assert again.changes == []
    assert client.called("share_repository") == client.called("unshare_repository") == []


def test_enforce_in_the_target_project_keeps_the_internal_remote(client):
    projects = two_projects(projects=["team-x"], project_aware=True)
    projects["team-x"] = {
        "repositories": {"enforce": True, "team-x-npm-local": {"type": "local", "package_type": "npm"}}
    }
    Engine(config(projects), client).run()
    result = Engine(config(projects), client).run()

    assert result.changes == []
    assert INTERNAL in client.repos


def test_removed_share_deletes_the_internal_remote_only_with_enforce(client):
    projects = two_projects(projects=["team-x"], project_aware=True)
    projects["team-x"] = {"repositories": {"team-x-npm-local": {"type": "local", "package_type": "npm"}}}
    Engine(config(projects), client).run()

    del projects["shared"]["repositories"]["shared-npm-remote"]["share_with"]
    result = Engine(config(projects), client).run()
    assert not result.failed
    assert client.repo_shares["shared-npm-remote"]["projects"] == set()
    assert INTERNAL in client.repos

    projects["team-x"]["repositories"]["enforce"] = True
    result = Engine(config(projects), client).run()
    assert [(c.action, c.entity) for c in result.changes] == [("delete", INTERNAL)]
    assert INTERNAL not in client.repos


def test_direct_share_is_recreated_as_project_aware(client, processor):
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": False})
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True)}
    changes = processor.process("shared", cfg, dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("update", False)]
    assert "share_with.project_aware: False -> True" in changes[0].details
    assert client.called("unshare_repository") == [("unshare_repository", "shared-npm-remote", "team-x")]
    assert client.called("share_repository") == [("share_repository", "shared-npm-remote", "team-x", False)]
    assert client.repo_shares["shared-npm-remote"]["project_aware"] is True


def test_project_aware_share_is_recreated_as_direct_when_the_flag_is_removed(client, processor):
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": False, "project_aware": True})
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"])}
    changes = processor.process("shared", cfg, dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("update", False)]
    assert client.called("unshare_repository") == [("unshare_repository", "shared-npm-remote", "team-x")]
    assert client.repo_shares["shared-npm-remote"]["project_aware"] is False


def test_mode_of_a_share_with_all_is_read_without_another_project_in_the_run(client, processor):
    existing_shared_remote(client, {"projects": set(), "all": True, "read_only": False, "project_aware": True})
    cfg = {"shared-npm-remote": shared_remote(all=True)}
    changes = processor.process("shared", cfg, dry_run=True)

    assert "share_with.project_aware: True -> False" in changes[0].details


@pytest.mark.parametrize("read_only", [True, False])
def test_project_aware_share_is_not_recreated_on_the_next_run(client, read_only):
    # shared_read_only is false for READ_ONLY_PROXIED; reading it recreated
    # a read-only project-aware share on every run.
    projects = two_projects(projects=["team-x"], project_aware=True, read_only=read_only)
    first = Engine(config(projects), client).run()
    assert not first.failed, [c.details for c in first.changes if c.error]
    assert client.get_repository_project_status("shared-npm-remote")["shared_read_only"] is False

    client.calls.clear()
    again = Engine(config(projects), client).run()
    assert again.changes == []
    assert client.called("share_repository") == client.called("unshare_repository") == []


def test_local_shared_project_aware_with_the_default_read_only_is_in_sync(client, processor):
    client.repos["shared-npm-local"] = {
        "key": "shared-npm-local",
        "rclass": "local",
        "packageType": "npm",
        "environments": ["DEV"],
        "projectKey": "shared",
    }
    client.repo_shares["shared-npm-local"] = {"projects": set(), "all": True, "read_only": True, "project_aware": True}
    cfg = {
        "shared-npm-local": {"type": "local", "package_type": "npm", "share_with": {"all": True, "project_aware": True}}
    }
    assert processor.process("shared", cfg, dry_run=False) == []
    assert client.called("unshare_repository_with_all") == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"share_permissions": "READ_ONLY", "shared_read_only": True}, (True, False)),
        ({"share_permissions": "READ_WRITE", "shared_read_only": False}, (False, False)),
        ({"share_permissions": "READ_ONLY_PROXIED", "shared_read_only": False}, (True, True)),
        ({"share_permissions": "READ_WRITE_PROXIED", "shared_read_only": False}, (False, True)),
        ({"share_permissions": "read_only_proxied"}, (True, True)),
    ],
)
def test_share_mode_is_read_from_share_permissions(processor, status, expected):
    assert processor._share_mode(status) == expected


@pytest.mark.parametrize("status", [{"shared_read_only": True}, {"shared_read_only": False}])
def test_share_mode_falls_back_to_the_deprecated_flag_before_7_174(client, processor, status):
    client.artifactory_version = "7.173.35"
    assert processor._share_mode(status) == (status["shared_read_only"], False)


@pytest.mark.parametrize("mode", [None, "PROXIED_READ_ONLY", ["READ_ONLY"]])
def test_unknown_sharing_mode_is_reported_instead_of_read_as_a_direct_share(client, processor, monkeypatch, mode):
    # Without a usable mode on 7.174+ the share would be recreated every run.
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": True, "project_aware": True})
    real = client.get_repository_project_status
    monkeypatch.setattr(
        client, "get_repository_project_status", lambda repo_key: {**real(repo_key), "share_permissions": mode}
    )
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True, read_only=True)}
    changes = processor.process("shared", cfg, dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("update", True)]
    assert "cannot read its sharing state" in changes[0].details
    assert "unknown sharing mode" in changes[0].details
    assert client.called("share_repository") == client.called("unshare_repository") == []


def test_virtual_cannot_list_a_project_aware_share_of_a_project_outside_the_run(client, processor):
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": True, "project_aware": True})
    virtual = {"team-x-npm-virtual": {"type": "virtual", "package_type": "npm", "repositories": ["shared-npm-remote"]}}
    processor.index_config({"team-x": virtual})
    changes = processor.process("team-x", virtual, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert f"only reaches it through an internal remote such as '{INTERNAL}'" in changes[0].details


def test_virtual_can_list_a_direct_share_of_a_project_outside_the_run(client, processor):
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": True})
    virtual = {"team-x-npm-virtual": {"type": "virtual", "package_type": "npm", "repositories": ["shared-npm-remote"]}}
    processor.index_config({"team-x": virtual})
    changes = processor.process("team-x", virtual, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", False)]


def test_read_only_share_on_an_older_instance_is_in_sync(client, processor):
    client.artifactory_version = "7.161.4"
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": True})
    assert "share_permissions" not in client.get_repository_project_status("shared-npm-remote")
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"], read_only=True)}
    assert processor.process("shared", cfg, dry_run=False) == []


def test_direct_shares_work_on_an_instance_without_project_aware_sharing(client, processor):
    client.artifactory_version = "7.161.4"
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": False})
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"])}
    assert processor.process("shared", cfg, dry_run=False) == []


def test_project_aware_on_an_older_instance_is_reported_in_dry_run(client, processor):
    client.artifactory_version = "7.173.35"
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True)}
    changes = processor.process("shared", cfg, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert "needs Artifactory >= 7.174.0, this instance runs 7.173.35" in changes[0].details


def test_virtual_cannot_include_a_project_aware_share_directly(client, processor):
    owner = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True)}
    virtual = {"team-x-npm-virtual": {"type": "virtual", "package_type": "npm", "repositories": ["shared-npm-remote"]}}
    processor.index_config({"shared": owner, "team-x": virtual})
    changes = processor.process("team-x", virtual, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert f"only reaches it through an internal remote such as '{INTERNAL}'" in changes[0].details


def test_virtual_over_the_internal_remote_converges_in_one_run(client):
    projects = two_projects(projects=["team-x"], project_aware=True)
    projects["team-x"] = {
        "repositories": {"team-x-npm-virtual": {"type": "virtual", "package_type": "npm", "repositories": [INTERNAL]}}
    }
    result = Engine(config(projects), client).run()

    assert not result.failed, [c.details for c in result.changes if c.error]
    assert [c[1] for c in client.called("create_repository")] == [
        "shared-npm-remote",
        INTERNAL,
        "team-x-npm-virtual",
    ]


def test_explicit_internal_remote_does_not_inherit_share_with_or_become_an_owner():
    defaults = {"repository": {"share_with": {"projects": ["team-y"], "project_aware": True}}}
    projects = {
        "team-x": {"repositories": {INTERNAL: {"environments": ["PROD"]}}},
        "team-y": {},
        "shared": {
            "repositories": {
                "shared-npm-remote": {
                    **shared_remote(projects=["team-x"], project_aware=True),
                }
            }
        },
    }
    cfg = config(projects, defaults)
    assert "share_with" not in cfg.projects["team-x"].sections["repositories"][INTERNAL]
    assert "repositories" not in cfg.projects["team-y"].sections


def test_generated_internal_remote_does_not_defeat_the_empty_enforce_guard(client):
    client.repos["team-x-old-local"] = {"key": "team-x-old-local", "rclass": "local", "projectKey": "team-x"}
    projects = two_projects(all=True, project_aware=True)
    projects["team-x"] = {"repositories": {"enforce": True}}
    result = Engine(config(projects), client).run()

    assert any("no entities" in error for error in result.errors)
    assert "team-x-old-local" in client.repos
    assert client.called("delete_repository") == []


def test_too_long_internal_remote_key_is_a_config_error():
    projects = {
        "platform-engineering-team": {},
        "shared": {
            "repositories": {
                "shared-docker-dockerhub-mirror-remote-cache": {
                    "type": "remote",
                    "package_type": "docker",
                    "url": "https://registry-1.docker.io",
                    "share_with": {"projects": ["platform-engineering-team"], "project_aware": True},
                }
            }
        },
    }
    with pytest.raises(ConfigError, match="longer than 64 characters"):
        config(projects)


def test_older_instance_reports_the_version_for_an_already_shared_repo(client, processor):
    client.artifactory_version = "7.161.4"
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": False})
    cfg = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True)}
    changes = processor.process("shared", cfg, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("update", True)]
    assert "needs Artifactory >= 7.174.0" in changes[0].details


def test_older_instance_reports_the_internal_remote_in_dry_run_too(client):
    client.artifactory_version = "7.173.35"
    result = Engine(config(two_projects(projects=["team-x"], project_aware=True)), client, dry_run=True).run()

    failed = {c.entity: c.details for c in result.changes if c.error}
    assert set(failed) == {"shared-npm-remote", INTERNAL}
    assert all("needs Artifactory >= 7.174.0" in details for details in failed.values())


def test_switch_to_project_aware_is_refused_while_a_virtual_lists_the_repo_directly(client, processor):
    existing_shared_remote(client, {"projects": {"team-x"}, "all": False, "read_only": False})
    owner = {"shared-npm-remote": shared_remote(projects=["team-x"], project_aware=True)}
    virtual = {"team-x-npm-virtual": {"type": "virtual", "package_type": "npm", "repositories": ["shared-npm-remote"]}}
    processor.index_config({"shared": owner, "team-x": virtual})
    changes = processor.process("shared", owner, dry_run=False)

    assert [(c.action, c.error) for c in changes] == [("update", True)]
    assert "virtual 'team-x-npm-virtual' of project 'team-x' lists it directly" in changes[0].details
    assert client.called("unshare_repository") == []


def test_internal_remote_without_a_project_aware_share_in_the_config_is_reported(client, processor):
    owner = {"shared-npm-remote": shared_remote(projects=["team-x"])}
    target = {
        INTERNAL: {
            "type": "remote",
            "package_type": "npm",
            "project_scoped_read_upstream": True,
            "upstream_repo_key": "shared-npm-remote",
        }
    }
    processor.index_config({"shared": owner, "team-x": target})
    changes = processor.process("team-x", target, dry_run=True)

    assert [(c.action, c.error) for c in changes] == [("create", True)]
    assert "does not share 'shared-npm-remote' project-aware with project 'team-x'" in changes[0].details
