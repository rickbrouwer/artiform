"""The shipped example configs are presented as the complete reference, so a
typo in them must fail the test suite, not the first user who copies them."""

from pathlib import Path

import pytest

from artiform.config import load_config
from artiform.engine import Engine

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("ARTIFACTORY_URL", "https://artifactory.example.com")
    monkeypatch.setenv("ARTIFACTORY_TOKEN", "my-access-token")
    monkeypatch.setenv("DOCKER_REMOTE_USERNAME", "pull-user")
    monkeypatch.setenv("DOCKER_REMOTE_PASSWORD", "s3cret")


@pytest.fixture
def multi_team_config():
    return load_config(EXAMPLES / "multi-team/artiform.yml")


def repositories(config):
    for project in config.projects.values():
        for key, spec in project.sections.get("repositories", {}).items():
            if key != "enforce":
                yield project.key, key, spec


@pytest.mark.parametrize("example", ["artiform.yml", "multi-team/artiform.yml"])
def test_shipped_example_passes_a_dry_run(example, client):
    config = load_config(EXAMPLES / example)
    result = Engine(config, client, dry_run=True).run()
    assert not result.failed, result.errors


def test_multi_team_share_targets_are_defined_projects(multi_team_config):
    for project_key, repo_key, spec in repositories(multi_team_config):
        share = spec.get("share_with") or {}
        for target in share.get("projects") or []:
            assert target in multi_team_config.projects, (
                f"{project_key}/{repo_key} is shared with {target!r}, which has no project file"
            )


def test_multi_team_virtual_members_are_defined_and_visible(multi_team_config):
    all_repos = {repo_key: (project_key, spec) for project_key, repo_key, spec in repositories(multi_team_config)}
    for project_key, repo_key, spec in repositories(multi_team_config):
        if spec.get("type") != "virtual":
            continue
        for member in spec.get("repositories") or []:
            assert member in all_repos, f"{repo_key} includes undefined repo {member}"
            owner, member_spec = all_repos[member]
            if owner == project_key:
                continue
            share = member_spec.get("share_with") or {}
            assert share.get("all") or project_key in (share.get("projects") or []), (
                f"{repo_key} includes {member}, which is not shared with {project_key!r}"
            )


def test_multi_team_roles_cover_the_environment_of_the_shared_remotes(multi_team_config):
    covered = {
        environment
        for role in multi_team_config.platform["roles"].values()
        if "DEPLOY_CACHE_REPOSITORY" in role.get("actions", [])
        for environment in role["environments"]
    }
    for project_key, repo_key, spec in repositories(multi_team_config):
        if spec.get("type") == "remote" and spec.get("share_with"):
            assert set(spec["environments"]) <= covered, f"{project_key}/{repo_key} is in an environment without cache"


def test_multi_team_cache_right_on_the_remotes_reaches_no_internal_environment(multi_team_config):
    # One action list per role: Deploy/Cache next to DEV or PROD would also
    # allow deploys to the teams' own repositories.
    remote_environments = {
        environment.casefold()
        for _, _, spec in repositories(multi_team_config)
        if spec.get("type") == "remote"
        for environment in spec["environments"]
    }
    assert remote_environments.isdisjoint({"dev", "prod"})
    roles = multi_team_config.platform["roles"]
    for name, role in roles.items():
        environments = {environment.casefold() for environment in role["environments"]}
        if environments & remote_environments:
            assert environments <= remote_environments, f"{name} reaches the remotes and an internal environment"
    assert roles["Developer"]["environments"] == ["DEV"]


def test_multi_team_people_get_no_role_that_deploys_to_an_internal_environment(multi_team_config):
    for project in multi_team_config.projects.values():
        for group, member in project.sections.get("members", {}).get("groups", {}).items():
            assert set(member["roles"]) <= {"Viewer", "Remote Cache User"}, f"{project.key}/{group}"
