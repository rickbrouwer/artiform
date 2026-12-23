import copy
import re

import pytest

from artiform.exceptions import ApiError, NotFoundError


class FakeClient:
    """In-memory stand-in for ArtifactoryClient with the same method surface
    and semantics (camelCase payloads, 404 behavior)."""

    base_url = "https://fake.example.com"

    def __init__(self):
        self.projects: dict[str, dict] = {}
        self.repos: dict[str, dict] = {}
        self.repo_shares: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.memberships: dict[tuple[str, str], dict[str, list[str]]] = {}
        self.oidc: dict[str, dict] = {}
        # integration name -> mapping name -> mapping.
        self.identity_mappings: dict[str, dict[str, dict]] = {}
        # True: a new mapping ends up global, whatever its scope says.
        self.identity_mappings_created_global = False
        self.policies: dict[str, dict] = {}
        self.xray_configs: dict[str, dict] = {}
        self.cleanup_api_available = True
        self.artifactory_version = "7.174.0"
        # False: an instance that does not know project-aware sharing.
        self.project_aware_sharing_available = True
        # None: Xray answers; otherwise every Xray call raises this error
        # (e.g. NotFoundError when Xray is not installed).
        self.xray_api_error: ApiError | None = None
        # repo key -> error raised by the per-repo GET only (e.g. 403).
        self.xray_config_errors: dict[str, ApiError] = {}
        self.fail_create_project = False
        # General configuration (config descriptor) as on a fresh instance,
        # trimmed to a few settings.
        self.system_config: dict = {
            "offlineMode": False,
            "fileUploadMaxSizeMb": 100,
            "revision": 0,
            "trashcanConfig": {"enabled": True, "allowPermDeletes": False, "retentionPeriodDays": 14},
        }
        # Group settings the server accepts but does not store (an older
        # version that does not know the field); "import" for the LDAP import.
        self.ignored_group_settings: set[str] = set()
        self.import_ignores_group_settings = False
        # Global environments and roles as on a fresh instance (the roles
        # trimmed to a few, with shortened action lists).
        self.environments: list[str] = ["DEV", "PROD"]
        self.roles: dict[str, dict] = {
            role["name"]: role
            for role in (
                {
                    "name": "Developer",
                    "description": "Developer Role",
                    "type": "PREDEFINED",
                    "environments": ["DEV"],
                    "actions": ["READ_REPOSITORY", "ANNOTATE_REPOSITORY", "DEPLOY_CACHE_REPOSITORY", "READ_BUILD"],
                },
                {
                    "name": "Viewer",
                    "description": "Viewer Role",
                    "type": "PREDEFINED",
                    "environments": ["DEV"],
                    "actions": ["READ_REPOSITORY", "READ_BUILD"],
                },
                {
                    "name": "Project Admin",
                    "description": "Project Admin Role",
                    "type": "ADMIN",
                    "environments": ["DEV", "PROD"],
                    "actions": ["READ_REPOSITORY", "MANAGE_MEMBERS", "MANAGE_RESOURCES"],
                },
            )
        }
        self.calls: list[tuple] = []

    def _record(self, *call):
        self.calls.append(call)

    def called(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]

    # -- system ---------------------------------------------------------------

    def version(self) -> str:
        return self.artifactory_version

    # -- global environments and roles ----------------------------------------------

    def list_environments(self):
        self._record("list_environments")
        return list(self.environments)

    def create_environment(self, name):
        self._record("create_environment", name)
        if len(name) > 32 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name):
            raise ApiError(400, f"invalid environment name: {name}")
        # Like the real API: unique ignoring case, stored in the given casing.
        if name.casefold() in {existing.casefold() for existing in self.environments}:
            raise ApiError(409, f"environment with the same name already exists: {name}")
        self.environments.append(name)
        # The Project Admin role always has every environment.
        for role in self.roles.values():
            if role["type"] == "ADMIN":
                role["environments"].append(name)

    def _find_role(self, name):
        # Like the real API: role names are looked up ignoring case.
        return next((role for key, role in self.roles.items() if key.casefold() == name.casefold()), None)

    def _check_role_environments(self, environments):
        # Like the real API: unlike environment creation, case-sensitive.
        unknown = [name for name in environments if name not in self.environments]
        if unknown:
            raise ApiError(400, f"Cannot set role environments that are not part of the project, got: {unknown}")

    def get_role(self, name):
        self._record("get_role", name)
        role = self._find_role(name)
        if role is None:
            return None
        # Like the real API: environments come back in an order of its own,
        # not the order they were sent in.
        return {**copy.deepcopy(role), "environments": sorted(role["environments"])}

    def create_role(self, payload):
        self._record("create_role", payload)
        if payload.get("type") != "CUSTOM_GLOBAL":
            raise ApiError(400, f"cannot create role with type `{payload.get('type')}`")
        if self._find_role(payload["name"]) is not None:
            raise ApiError(409, f"Role `{payload['name']}` already exists and cannot be added")
        self._check_role_environments(payload.get("environments", []))
        # Like the real API: without environments a role gets [DEV].
        self.roles[payload["name"]] = {
            **copy.deepcopy(payload),
            "environments": list(payload.get("environments") or ["DEV"]),
            "actions": list(dict.fromkeys(payload.get("actions", []))),
        }

    def update_role(self, name, payload):
        self._record("update_role", name, payload)
        current = self._find_role(name)
        if current is None:
            raise NotFoundError(f"Could not find role `{name}` configuration")
        if payload.get("name") != name:
            raise ApiError(400, "role name mismatch requested role name doesn't match the body role name")
        if payload.get("type") != current["type"]:
            raise ApiError(400, "Role type conflict. role type is not editable")
        environments = list(payload.get("environments") or ["DEV"])
        actions = list(dict.fromkeys(payload.get("actions", [])))
        if current["type"] != "CUSTOM_GLOBAL" and payload.get("description") != current.get("description"):
            raise ApiError(400, "Role description conflict. role description is not editable")
        if current["type"] == "ADMIN" and set(environments) != set(self.environments):
            raise ApiError(400, "Project Admin should contain all global and project environments")
        if current["name"] == "Viewer" and set(actions) != set(current["actions"]):
            raise ApiError(400, 'Invalid edit operation: "Viewer" roles "Actions" cannot be edited')
        self._check_role_environments(environments)
        # Like the real API: PUT replaces the role. Omitted actions become
        # empty and omitted environments [DEV]; only the description is kept.
        current["environments"] = environments
        current["actions"] = actions
        if "description" in payload:
            current["description"] = payload["description"]

    # -- general configuration -------------------------------------------------------

    def get_system_configuration(self):
        self._record("get_system_configuration")

        def render(value):
            if isinstance(value, dict):
                return "".join(f"<{key}>{render(item)}</{key}>" for key, item in value.items())
            return str(value).lower() if isinstance(value, bool) else str(value)

        # Like the real API: XML, namespaced with the schema version.
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<config xmlns="http://artifactory.jfrog.org/xsd/3.5.11">{render(self.system_config)}</config>'
        )

    def patch_system_configuration(self, changes):
        self._record("patch_system_configuration", changes)

        def merge(target, source):
            for key, value in source.items():
                if key not in target:
                    raise ApiError(400, f'Key "{key}" is not part of the configuration')
                if isinstance(value, dict):
                    merge(target[key], value)
                else:
                    target[key] = value

        merge(self.system_config, changes)
        # Like the real API: every patch raises the revision, also when the
        # values were already equal.
        self.system_config["revision"] += 1

    # -- projects ---------------------------------------------------------------

    def list_projects(self):
        return list(self.projects.values())

    def get_project(self, project_key):
        return self.projects.get(project_key)

    def create_project(self, payload):
        self._record("create_project", payload)
        if self.fail_create_project:
            raise ApiError(400, "project quota exceeded")
        self.projects[payload["project_key"]] = dict(payload)

    def update_project(self, project_key, payload):
        self._record("update_project", project_key, payload)
        self.projects[project_key] = dict(payload)

    def delete_project(self, project_key):
        self._record("delete_project", project_key)
        del self.projects[project_key]

    # -- repositories -------------------------------------------------------------

    def list_repositories(self, project_key=None):
        # Like the real API, the project filter returns both repos assigned
        # to the project and repos shared with it.
        result = []
        for key, cfg in self.repos.items():
            if project_key is None:
                result.append({"key": key})
                continue
            assigned = cfg.get("projectKey") == project_key
            shares = self.repo_shares.get(key)
            shared = bool(shares and (shares["all"] or project_key in shares["projects"]))
            if assigned or shared:
                result.append({"key": key})
        return result

    def get_repository(self, repo_key):
        config = self.repos.get(repo_key)
        if config is not None and "password" in config:
            # Like the real API: the password of a remote repo is returned
            # encrypted, never as the configured plaintext.
            config = {**config, "password": "AP2EncryptedByArtifactory"}
        return config

    def _check_virtual_members(self, config: dict) -> None:
        # Like the real API: a virtual may only include repos assigned to or
        # shared with its own project ("Virtual repository must include only
        # repositories from the same project it was created with").
        if config.get("rclass") != "virtual":
            return
        project_key = config.get("projectKey")
        for member in config.get("repositories", []):
            member_cfg = self.repos.get(member)
            shares = self.repo_shares.get(member, {"projects": set(), "all": False})
            if member_cfg is None or not (
                member_cfg.get("projectKey") == project_key or shares["all"] or project_key in shares["projects"]
            ):
                raise ApiError(
                    400,
                    "Virtual repository must include only repositories from "
                    f"the same project it was created with: {member}",
                )

    def create_repository(self, repo_key, payload):
        self._record("create_repository", repo_key, payload)
        self._check_virtual_members(payload)
        # Like the real API: an internal remote needs an upstream that is
        # shared project-aware with its project.
        if payload.get("projectScopedReadUpstream"):
            upstream = payload.get("upstreamRepoKey")
            shares = self.repo_shares.get(upstream) or {}
            project_key = payload.get("projectKey")
            if not (shares.get("project_aware") and (shares["all"] or project_key in shares["projects"])):
                raise ApiError(400, f"upstreamRepoKey {upstream} is not a repository shared with the project")
        self.repos[repo_key] = {"key": repo_key, **payload}

    def update_repository(self, repo_key, payload):
        self._record("update_repository", repo_key, payload)
        merged = dict(self.repos[repo_key])
        # Mirror the real API: projectKey in an update payload is ignored.
        merged.update({k: v for k, v in payload.items() if k != "projectKey"})
        self._check_virtual_members(merged)
        self.repos[repo_key] = merged

    def delete_repository(self, repo_key):
        self._record("delete_repository", repo_key)
        del self.repos[repo_key]
        self.repo_shares.pop(repo_key, None)
        self.xray_configs.pop(repo_key, None)

    def attach_repository(self, repo_key, project_key, force=True):
        self._record("attach_repository", repo_key, project_key, force)
        self.repos[repo_key]["projectKey"] = project_key

    # -- project sharing ----------------------------------------------------------

    def _shares(self, repo_key):
        return self.repo_shares.setdefault(repo_key, {"projects": set(), "all": False, "read_only": False})

    def get_repository_project_status(self, repo_key):
        self._record("get_repository_project_status", repo_key)
        repo = self.repos.get(repo_key)
        if repo is None:
            return None
        shares = self.repo_shares.get(repo_key, {"projects": set(), "all": False, "read_only": False})
        return {
            "resource_name": repo_key,
            "assigned_to": repo.get("projectKey"),
            "environments": repo.get("environments", []),
            "shared_with_projects": sorted(shares["projects"]),
            "shared_with_all_projects": shares["all"],
            "shared_read_only": shares["read_only"],
        }

    def list_connectable_repositories(self, project_key, key_search):
        self._record("list_connectable_repositories", project_key, key_search)
        if not self.project_aware_sharing_available:
            raise NotFoundError("Not Found")
        return [
            key
            for key, shares in self.repo_shares.items()
            if key_search in key
            and shares.get("project_aware")
            and (shares["all"] or project_key in shares["projects"])
            and self.repos[key].get("projectKey") != project_key
        ]

    def share_repository(self, repo_key, target_project_key, read_only, project_aware=False):
        self._record("share_repository", repo_key, target_project_key, read_only)
        shares = self._shares(repo_key)
        shares["projects"].add(target_project_key)
        shares["read_only"] = read_only
        shares["project_aware"] = project_aware

    def unshare_repository(self, repo_key, target_project_key):
        self._record("unshare_repository", repo_key, target_project_key)
        self._shares(repo_key)["projects"].discard(target_project_key)

    def share_repository_with_all(self, repo_key, read_only, project_aware=False):
        self._record("share_repository_with_all", repo_key, read_only)
        shares = self._shares(repo_key)
        shares["all"] = True
        shares["read_only"] = read_only
        shares["project_aware"] = project_aware

    def unshare_repository_with_all(self, repo_key):
        self._record("unshare_repository_with_all", repo_key)
        self._shares(repo_key)["all"] = False

    # -- Xray repository configuration ----------------------------------------------

    def xray_version(self):
        self._record("xray_version")
        if self.xray_api_error is not None:
            raise self.xray_api_error
        return "3.140.0"

    def get_xray_repo_config(self, repo_key):
        self._record("get_xray_repo_config", repo_key)
        if isinstance(self.xray_api_error, NotFoundError):
            # Like the real client: a 404 reads as "no configuration".
            return None
        if self.xray_api_error is not None:
            raise self.xray_api_error
        if repo_key in self.xray_config_errors:
            raise self.xray_config_errors[repo_key]
        return self.xray_configs.get(repo_key)

    def set_xray_repo_config(self, repo_key, payload):
        self._record("set_xray_repo_config", repo_key, payload)
        if self.xray_api_error is not None:
            raise self.xray_api_error
        # Only repositories Xray indexes can be configured (the UI offers the
        # settings on indexed resources only).
        repo = self.repos.get(repo_key)
        if repo is None or repo.get("xrayIndex") is not True:
            raise ApiError(400, f"repository {repo_key} is not indexed by Xray")
        paths = payload.get("repo_paths_config")
        if paths is not None:
            # All pattern fields are mandatory in the API, as is the
            # all_other_artifacts setting next to patterns.
            for pattern in paths.get("patterns", []):
                assert set(pattern) == {"include", "exclude", "index_new_artifacts", "retention_in_days"}, pattern
            assert "all_other_artifacts" in paths
        self.xray_configs[repo_key] = {"repo_name": repo_key, **payload}

    # -- groups -------------------------------------------------------------------

    def get_group(self, name):
        return self.groups.get(name)

    def import_ldap_group(self, name, ldap_group_setting, settings=None):
        self._record("import_ldap_group", name, ldap_group_setting, *([settings] if settings else []))
        stored = {} if self.import_ignores_group_settings else self._stored_group_settings(settings or {})
        self.groups[name] = {"name": name, "realm": "ldap", **stored}

    def _stored_group_settings(self, settings):
        return {key: value for key, value in settings.items() if key not in self.ignored_group_settings}

    def update_group(self, name, payload):
        self._record("update_group", name, payload)
        if name not in self.groups:
            raise NotFoundError(f"group {name} not found")
        # PATCH: only the given fields change.
        self.groups[name].update(self._stored_group_settings(payload))

    # -- OIDC integrations and identity mappings ---------------------------------------
    # Modeled on the JFrog documentation only; not verified against a server.

    def list_oidc_configurations(self):
        return copy.deepcopy(list(self.oidc.values()))

    def get_oidc_configuration(self, name):
        return copy.deepcopy(self.oidc.get(name))

    def create_oidc_configuration(self, payload):
        self._record("create_oidc_configuration", payload)
        if payload["name"] in self.oidc:
            raise ApiError(409, f"OIDC configuration {payload['name']} already exists")
        self.oidc[payload["name"]] = copy.deepcopy(payload)

    def update_oidc_configuration(self, name, payload):
        self._record("update_oidc_configuration", name, payload)
        if name not in self.oidc:
            raise NotFoundError("OIDC configuration not found")
        # Treated as a full replace, the worst case for the caller.
        self.oidc[name] = copy.deepcopy(payload)

    def _mappings(self, provider):
        if provider not in self.oidc:
            raise NotFoundError("OIDC configuration not found")
        return self.identity_mappings.setdefault(provider, {})

    def list_identity_mappings(self, provider, project_key):
        mappings = self._mappings(provider).values()
        return copy.deepcopy([mapping for mapping in mappings if mapping.get("project_key") == project_key])

    def create_identity_mapping(self, provider, project_key, payload):
        self._record("create_identity_mapping", provider, project_key, payload)
        mappings = self._mappings(provider)
        if payload["name"] in mappings:
            raise ApiError(409, f"identity mapping {payload['name']} already exists")
        stored = copy.deepcopy(payload)
        # As documented: the project is derived from the roles scope.
        match = re.match(r"applied-permissions/roles:([^:]+):", payload["token_spec"]["scope"])
        if match and not self.identity_mappings_created_global:
            stored["project_key"] = match.group(1)
        mappings[payload["name"]] = stored

    def update_identity_mapping(self, provider, project_key, name, payload):
        self._record("update_identity_mapping", provider, project_key, name, payload)
        mappings = self._mappings(provider)
        if name not in mappings:
            raise NotFoundError("Identity mapping not found")
        # Treated as a full replace, the worst case for the caller.
        mappings[name] = copy.deepcopy(payload)

    def delete_identity_mapping(self, provider, project_key, name):
        self._record("delete_identity_mapping", provider, project_key, name)
        mappings = self._mappings(provider)
        if name not in mappings:
            raise NotFoundError("Identity mapping not found")
        del mappings[name]

    # -- membership -----------------------------------------------------------------

    def list_project_members(self, project_key, kind):
        if project_key not in self.projects:
            raise NotFoundError(f"project {project_key} not found")
        members = self.memberships.get((project_key, kind), {})
        return [{"name": name, "roles": roles} for name, roles in members.items()]

    def set_project_member(self, project_key, kind, name, roles):
        self._record("set_project_member", project_key, kind, name, roles)
        self.memberships.setdefault((project_key, kind), {})[name] = list(roles)

    def remove_project_member(self, project_key, kind, name):
        self._record("remove_project_member", project_key, kind, name)
        del self.memberships[(project_key, kind)][name]

    # -- cleanup policies --------------------------------------------------------------

    def list_cleanup_policies(self, project_key):
        if not self.cleanup_api_available:
            raise NotFoundError("cleanup API not found")
        # Like the real API, the listing also returns global/system policies
        # (no projectKey) alongside the project's own, and carries the
        # projectKey in the summary when the policy declares one.
        return [
            {
                "key": key,
                **({"projectKey": policy["projectKey"]} if "projectKey" in policy else {}),
            }
            for key, policy in self.policies.items()
            if policy.get("projectKey") in (project_key, None, "")
        ]

    def get_cleanup_policy(self, policy_key):
        policy = self.policies.get(policy_key)
        if policy is None:
            return None
        # Like the real API, the GET response does not echo projectKey.
        return {k: v for k, v in policy.items() if k != "projectKey"}

    def create_cleanup_policy(self, policy_key, payload):
        if not self.cleanup_api_available:
            raise NotFoundError("cleanup API not found")
        self._record("create_cleanup_policy", policy_key, payload)
        assert payload.get("enabled") is False, "API requires enabled=false at creation"
        self.policies[policy_key] = dict(payload)

    def update_cleanup_policy(self, policy_key, payload):
        self._record("update_cleanup_policy", policy_key, payload)
        current = self.policies[policy_key]
        # Like the real API: a PUT may not change enablement, and a missing
        # 'enabled' field reads as false.
        if bool(payload.get("enabled")) != bool(current.get("enabled")):
            raise ApiError(400, "please use a dedicated endpoint to enable or disable a policy")
        current.update(payload)

    def set_cleanup_policy_enabled(self, policy_key, enabled):
        self._record("set_cleanup_policy_enabled", policy_key, enabled)
        self.policies[policy_key]["enabled"] = enabled

    def delete_cleanup_policy(self, policy_key):
        self._record("delete_cleanup_policy", policy_key)
        del self.policies[policy_key]


@pytest.fixture
def client():
    return FakeClient()
