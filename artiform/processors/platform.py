from artiform.client import ArtifactoryClient
from artiform.exceptions import ArtiformError
from artiform.processors.base import SectionProcessor

LDAP_KEY = "import_from_ldap"

# Stands in for the project key in logs and changes: platform/roles/<name>.
PLATFORM = "platform"


class EnvironmentsProcessor(SectionProcessor):
    """Creates missing global environments. An environment has no settings,
    so there is nothing to update, and platform never deletes."""

    section = "environments"

    def desired_entities(self, project_key: str, cfg: dict) -> dict[str, dict]:
        return dict(cfg)

    def current_entities(self, project_key: str, desired: dict[str, dict]) -> dict[str, dict]:
        # Environment names are unique ignoring case.
        existing = {name.casefold() for name in self.client.list_environments()}
        return {name: {} for name in desired if name.casefold() in existing}

    def create_entity(self, project_key: str, name: str, desired: dict) -> None:
        self.client.create_environment(name)

    def update_entity(self, project_key: str, name: str, desired: dict, current: dict) -> None:
        raise ArtiformError("global environments have nothing to update")

    def delete_entity(self, project_key: str, name: str) -> None:
        raise ArtiformError("platform never deletes environments")


class RolesProcessor(SectionProcessor):
    """Manages global roles: updates the configured fields of an existing
    (predefined or custom) role and creates an unknown one as a custom
    global role. Only configured fields are compared; a configured list is
    authoritative for that field."""

    section = "roles"

    def __init__(self, client: ArtifactoryClient, configured_environments: list[str]):
        super().__init__(client)
        # casefolded name -> the casing to send. Roles, unlike environments,
        # only accept an environment in its exact casing.
        self._environments = {name.casefold(): name for name in configured_environments}

    def desired_entities(self, project_key: str, cfg: dict) -> dict[str, dict]:
        return dict(cfg)

    def current_entities(self, project_key: str, desired: dict[str, dict]) -> dict[str, dict]:
        # The server's casing wins over the configured one.
        self._environments.update({name.casefold(): name for name in self.client.list_environments()})
        current = {}
        for name in desired:
            role = self.client.get_role(name)
            if role is None:
                continue
            if role.get("type") == "ADMIN":
                # Artifactory adds every new environment to this role, so the
                # ones a dry-run only plans count as present already.
                have = {environment.casefold() for environment in role.get("environments") or []}
                planned = [env for key, env in self._environments.items() if key not in have]
                role = {**role, "environments": [*(role.get("environments") or []), *planned]}
            current[name] = role
        return current

    def validate_entity(
        self,
        project_key: str,
        name: str,
        desired: dict,
        desired_all: dict[str, dict],
        current_all: dict[str, dict],
    ) -> None:
        current = current_all.get(name)
        if current is None:
            missing = [field for field in ("environments", "actions") if field not in desired]
            if missing:
                raise ArtiformError(
                    f"a new role needs 'environments' and 'actions' (missing: {', '.join(missing)}); "
                    "Artifactory would otherwise create it with [DEV] and no actions"
                )
        elif current.get("type") == "ADMIN":
            raise ArtiformError(
                "this is the Project Admin role (type ADMIN), which Artifactory does not allow to be "
                "changed; it always has every environment and action"
            )
        self._server_environments(desired.get("environments", []))

    def entity_needs_update(self, current: dict, desired: dict) -> bool:
        return bool(self._differences(current, desired))

    def describe_update(self, current: dict, desired: dict) -> str:
        return "; ".join(self._differences(current, desired))

    def describe_create(self, desired: dict) -> str:
        return "; ".join(self._list_differences({}, desired))

    def create_entity(self, project_key: str, name: str, desired: dict) -> None:
        self.client.create_role(
            {
                "name": name,
                "type": "CUSTOM_GLOBAL",
                **desired,
                "environments": self._server_environments(desired["environments"]),
            }
        )

    def update_entity(self, project_key: str, name: str, desired: dict, current: dict) -> None:
        # PUT replaces the whole role, so the configured fields go on top of
        # the current role; unmanaged fields would otherwise be reset.
        payload = {**current, **desired}
        if "environments" in desired:
            payload["environments"] = self._server_environments(desired["environments"])
        # The name in the body must equal the one in the path exactly.
        self.client.update_role(current["name"], payload)

    def delete_entity(self, project_key: str, name: str) -> None:
        raise ArtiformError("platform never deletes roles")

    def _server_environments(self, names: list[str]) -> list[str]:
        unknown = [name for name in names if name.casefold() not in self._environments]
        if unknown:
            raise ArtiformError(
                f"environment(s) {', '.join(unknown)} do not exist in Artifactory and are not in platform.environments"
            )
        return [self._environments[name.casefold()] for name in names]

    @staticmethod
    def _list_differences(current: dict, desired: dict) -> list[str]:
        """Every added (+) and removed (-) environment and action by name,
        never truncated: a removed right must be visible in the plan."""
        out = []
        for field, key in (("environments", str.casefold), ("actions", str)):
            if field not in desired:
                continue
            have = {key(value): value for value in current.get(field) or []}
            want = {key(value): value for value in desired[field]}
            changes = [f"+{want[k]}" for k in sorted(want.keys() - have.keys())]
            changes += [f"-{have[k]}" for k in sorted(have.keys() - want.keys())]
            if changes:
                out.append(f"{field}: {' '.join(changes)}")
        return out

    def _differences(self, current: dict, desired: dict) -> list[str]:
        out = self._list_differences(current, desired)
        # A role without a description equals an empty one.
        if "description" in desired and desired["description"] != (current.get("description") or ""):
            out.append(f"description: {current.get('description')!r} -> {desired['description']!r}")
        return out


class GroupsProcessor(SectionProcessor):
    """Manages the instance-wide settings of groups, such as admin
    privileges. An existing group is updated; a missing one is imported from
    LDAP when 'import_from_ldap' names the LDAP group setting. Membership of
    a group is not touched."""

    section = "groups"

    def desired_entities(self, project_key: str, cfg: dict) -> dict[str, dict]:
        return dict(cfg)

    def current_entities(self, project_key: str, desired: dict[str, dict]) -> dict[str, dict]:
        current = {}
        for name in desired:
            group = self.client.get_group(name)
            if group is not None:
                current[name] = group
        return current

    def validate_entity(
        self,
        project_key: str,
        name: str,
        desired: dict,
        desired_all: dict[str, dict],
        current_all: dict[str, dict],
    ) -> None:
        if name not in current_all and LDAP_KEY not in desired:
            raise ArtiformError(
                f"Group {name!r} does not exist in Artifactory; "
                "set 'import_from_ldap: <ldap-group-setting>' to import it, "
                "or create the group first"
            )

    def entity_needs_update(self, current: dict, desired: dict) -> bool:
        return bool(self._differences(current, desired))

    def describe_update(self, current: dict, desired: dict) -> str:
        return "; ".join(self._differences(current, desired))

    def describe_create(self, desired: dict) -> str:
        return "; ".join(f"{key}: {value!r}" for key, value in self._settings(desired).items())

    def create_entity(self, project_key: str, name: str, desired: dict) -> None:
        self.client.import_ldap_group(name, desired[LDAP_KEY], self._settings(desired))
        # In case the import does not take the settings along.
        imported = self.client.get_group(name) or {}
        if self._changed(imported, desired):
            self.update_entity(project_key, name, desired, imported)

    def update_entity(self, project_key: str, name: str, desired: dict, current: dict) -> None:
        self.client.update_group(name, self._changed(current, desired))
        # A right reported as granted must really be there: an Artifactory
        # that does not know a field may accept and ignore it.
        ignored = self._changed(self.client.get_group(name) or {}, desired)
        if ignored:
            raise ArtiformError(
                f"Artifactory accepted the update but did not apply: {', '.join(sorted(ignored))} "
                "(this Artifactory version may not support the setting)"
            )

    def delete_entity(self, project_key: str, name: str) -> None:
        raise ArtiformError("platform never deletes groups")

    @staticmethod
    def _settings(desired: dict) -> dict:
        # import_from_ldap is a provisioning hint, not state.
        return {key: value for key, value in desired.items() if key != LDAP_KEY}

    def _differences(self, current: dict, desired: dict) -> list[str]:
        out = []
        for key, want in self._changed(current, desired).items():
            out.append(f"{key}: {self._current_value(current, key)!r} -> {want!r}")
        return out

    def _changed(self, current: dict, desired: dict) -> dict:
        """The configured settings that differ from the group as it is."""
        return {key: want for key, want in self._settings(desired).items() if self._current_value(current, key) != want}

    @staticmethod
    def _current_value(current: dict, key: str):
        have = current.get(key)
        if have is None:
            # A field the server leaves out is off (or empty).
            return "" if key == "description" else False
        return have
