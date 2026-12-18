import re

from artiform.exceptions import ArtiformError, NotFoundError
from artiform.processors.base import SectionProcessor
from artiform.util import deep_merge

SCOPE_PREFIX = "applied-permissions/roles:"
# Fields that live in the token_spec of a mapping.
TOKEN_SPEC_KEYS = ("username", "audience", "expires_in")
_ROLE_RE = re.compile(r'"([^"]*)"|([^,"]+)')


class IdentityMappingsProcessor(SectionProcessor):
    """Manages the identity mappings of a project: which OIDC token claims
    get which project roles. Entities are keyed as '<integration>/<name>'.
    Only mappings Artifactory reports as scoped to the project are seen, so
    enforce never touches a global mapping or one of another project.
    Only configured fields are compared."""

    section = "identity_mappings"

    def desired_entities(self, project_key: str, cfg: dict) -> dict[str, dict]:
        return {
            f"{provider}/{name}": {**spec, "roles": sorted(spec["roles"])}
            for provider, mappings in cfg.items()
            for name, spec in mappings.items()
        }

    def current_entities(self, project_key: str, desired: dict[str, dict]) -> dict[str, dict]:
        entities = {}
        # Every integration, so enforce also finds the mappings of one that
        # is no longer in the config.
        for provider in sorted(integration["name"] for integration in self.client.list_oidc_configurations()):
            for mapping in self._project_mappings(provider, project_key):
                entities[f"{provider}/{mapping['name']}"] = self._normalize(project_key, mapping)
        return entities

    def entity_needs_update(self, current: dict, desired: dict) -> bool:
        return bool(self._differences(current, desired))

    def describe_update(self, current: dict, desired: dict) -> str:
        return "; ".join(self._differences(current, desired))

    def describe_create(self, desired: dict) -> str:
        return f"roles: {desired['roles']}; claims: {desired['claims']!r}"

    def create_entity(self, project_key: str, name: str, desired: dict) -> None:
        provider, mapping_name = name.split("/", 1)
        self.client.create_identity_mapping(provider, project_key, self._payload(project_key, mapping_name, desired))
        if mapping_name in {mapping["name"] for mapping in self._project_mappings(provider, project_key)}:
            return
        # Outside the project it would keep handing out tokens, invisible to
        # later runs.
        problem = f"Artifactory created the mapping, but not in the scope of project {project_key!r}"
        try:
            self.client.delete_identity_mapping(provider, project_key, mapping_name)
        except ArtiformError as exc:
            raise ArtiformError(f"{problem}, and removing it failed ({exc}); remove it by hand") from exc
        raise ArtiformError(f"{problem}; it was removed again")

    def update_entity(self, project_key: str, name: str, desired: dict, current: dict) -> None:
        provider, mapping_name = name.split("/", 1)
        # The whole mapping goes back with the configured fields on top, in
        # case PUT resets what is left out. Claims are replaced, not merged.
        payload = deep_merge(current["raw"], self._payload(project_key, mapping_name, desired))
        payload["claims"] = desired["claims"]
        self.client.update_identity_mapping(provider, project_key, mapping_name, payload)

    def delete_entity(self, project_key: str, name: str) -> None:
        provider, mapping_name = name.split("/", 1)
        self.client.delete_identity_mapping(provider, project_key, mapping_name)

    def _project_mappings(self, provider: str, project_key: str) -> list[dict]:
        try:
            mappings = self.client.list_identity_mappings(provider, project_key)
        except NotFoundError:
            # Project does not exist yet (dry-run before creation).
            return []
        # Filtered here as well: a server that ignores the project filter
        # must not hand enforce the mappings of others.
        return [mapping for mapping in mappings if mapping.get("project_key") == project_key]

    @staticmethod
    def _normalize(project_key: str, mapping: dict) -> dict:
        token_spec = mapping.get("token_spec") or {}
        scope = token_spec.get("scope") or ""
        # Roles of any other project do not count, so the scope gets rewritten.
        prefix = f"{SCOPE_PREFIX}{project_key}:"
        roles = scope[len(prefix) :] if scope.startswith(prefix) else ""
        return {
            "description": mapping.get("description") or "",
            "priority": mapping.get("priority"),
            "claims": mapping.get("claims") or {},
            "roles": sorted(filter(None, (quoted or bare.strip() for quoted, bare in _ROLE_RE.findall(roles)))),
            **{key: token_spec.get(key) for key in TOKEN_SPEC_KEYS},
            "raw": mapping,
        }

    @staticmethod
    def _payload(project_key: str, name: str, desired: dict) -> dict:
        roles = ",".join(f'"{role}"' for role in desired["roles"])
        payload: dict = {
            "name": name,
            "claims": desired["claims"],
            "token_spec": {"scope": f"{SCOPE_PREFIX}{project_key}:{roles}"},
        }
        for key in ("description", "priority"):
            if key in desired:
                payload[key] = desired[key]
        for key in TOKEN_SPEC_KEYS:
            if key in desired:
                payload["token_spec"][key] = desired[key]
        return payload

    @staticmethod
    def _differences(current: dict, desired: dict) -> list[str]:
        """Whole values, never truncated: a changed claim or role must be
        visible in the plan."""
        return [f"{key}: {current.get(key)!r} -> {want!r}" for key, want in desired.items() if current.get(key) != want]
