"""Global environments and roles, which Artifactory OSS supports in full, so
these tests apply for real. Platform never deletes, so the names are fixed
and the tests pass again on an instance where they already ran. The general
settings work on OSS too. Groups and OIDC integrations are not available on
OSS; only that failure is tested."""

import re

import pytest
import requests

from artiform.config import Config, parse_config
from artiform.exceptions import ApiError
from tests.acceptance.helpers import TOKEN, URL, changes, run

ENVIRONMENT = "ACCEPTANCE"
ROLE = "Acceptance Cache User"
PLATFORM = {
    "environments": [ENVIRONMENT],
    "roles": {
        # Predefined: only the environments are managed.
        "Developer": {"environments": ["DEV", ENVIRONMENT]},
        # Its actions cannot be edited, its environments can.
        "Viewer": {"environments": ["DEV", "PROD"]},
        ROLE: {
            "description": "Read and cache through shared remotes",
            "environments": [ENVIRONMENT],
            "actions": ["READ_REPOSITORY", "DEPLOY_CACHE_REPOSITORY"],
        },
    },
}


def platform_config(platform: dict) -> Config:
    # No projects: OSS cannot create them.
    return parse_config({"config_version": 1, "artifactory": {"url": URL, "token": TOKEN}, "platform": platform})


def test_platform_converges_and_a_second_run_has_no_changes(client):
    developer_actions = client.get_role("Developer")["actions"]

    assert not run(client, platform_config(PLATFORM)).failed

    assert ENVIRONMENT in client.list_environments()
    developer = client.get_role("Developer")
    # The server returns environments in an order of its own.
    assert sorted(developer["environments"]) == ["ACCEPTANCE", "DEV"]
    # PUT replaces the whole role; the unmanaged actions must have survived.
    assert developer["actions"] == developer_actions
    assert sorted(client.get_role("Viewer")["environments"]) == ["DEV", "PROD"]
    assert client.get_role(ROLE) == {
        "name": ROLE,
        "type": "CUSTOM_GLOBAL",
        "description": "Read and cache through shared remotes",
        "environments": [ENVIRONMENT],
        "actions": ["READ_REPOSITORY", "DEPLOY_CACHE_REPOSITORY"],
    }

    second = run(client, platform_config(PLATFORM))
    assert not second.failed
    assert second.changes == []


def test_environment_in_another_casing_is_recognized_and_sent_as_the_server_has_it(client):
    run(client, platform_config(PLATFORM))
    lowercase = {"environments": [ENVIRONMENT.lower()], "roles": {ROLE: {"environments": [ENVIRONMENT.lower()]}}}

    result = run(client, platform_config(lowercase))

    assert not result.failed
    assert result.changes == []
    # The quirk behind it: a role only accepts the exact casing.
    role = client.get_role(ROLE)
    with pytest.raises(ApiError) as exc:
        client.update_role(ROLE, {**role, "environments": [ENVIRONMENT.lower()]})
    assert exc.value.status_code == 400


def test_dry_run_reports_invalid_role_changes_without_writing(client):
    platform = {
        "roles": {
            "Viewer": {"environments": ["DEV", "DOES-NOT-EXIST"]},
            "Acceptance Never Created": {"environments": ["DEV"]},
            "Project Admin": {"actions": ["READ_REPOSITORY"]},
        }
    }
    viewer = client.get_role("Viewer")

    result = run(client, platform_config(platform), dry_run=True)

    assert result.failed
    assert changes(result) == set()
    assert len([change for change in result.changes if change.error]) == 3
    assert client.get_role("Viewer") == viewer
    assert client.get_role("Acceptance Never Created") is None


def test_groups_fail_cleanly_on_oss(client):
    # The groups API answers 403 on OSS; that must fail the run, not crash it.
    result = run(client, platform_config({"groups": {"acceptance-admins": {"admin_privileges": True}}}))

    assert result.failed
    assert any("platform/groups" in error and "403" in error for error in result.errors)


def test_oidc_fails_cleanly_on_oss(client):
    # Like groups: 403 on OSS.
    result = run(client, platform_config({"oidc": {"acceptance-gitlab": {"issuer_url": "https://gitlab.example.com"}}}))

    assert result.failed
    assert any("platform/oidc" in error and "403" in error for error in result.errors)


def test_settings_are_applied_and_a_second_run_does_not_touch_the_configuration(client):
    settings = {"file_upload_max_size_mb": 123, "trashcan_config": {"enabled": True, "retention_period_days": 21}}

    assert not run(client, platform_config({"settings": settings})).failed

    xml = client.get_system_configuration()
    assert "<fileUploadMaxSizeMb>123</fileUploadMaxSizeMb>" in xml
    assert "<retentionPeriodDays>21</retentionPeriodDays>" in xml

    # Every patch raises the revision, also with equal values.
    second = run(client, platform_config({"settings": settings}))
    assert not second.failed
    assert second.changes == []
    revision = re.search(r"<revision>(\d+)</revision>", xml)
    assert revision is not None
    assert revision.group(0) in client.get_system_configuration()


def test_settings_patch_only_accepts_yaml_and_known_keys(client):
    with pytest.raises(ApiError) as exc:
        client.patch_system_configuration({"noSuchSetting": 1})

    assert exc.value.status_code == 400
    assert "not part of the configuration" in str(exc.value)

    response = requests.patch(
        f"{URL}/artifactory/api/system/configuration",
        json={"fileUploadMaxSizeMb": 123},
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=30,
    )
    assert response.status_code == 415
