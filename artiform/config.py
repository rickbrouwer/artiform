import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from artiform.exceptions import ConfigError
from artiform.util import deep_merge

SUPPORTED_CONFIG_VERSION = 1

KNOWN_TOP_LEVEL_KEYS = {
    "config_version",
    "artifactory",
    "defaults",
    "enforce_projects",
    "include_projects",
    "platform",
    "projects",
}
KNOWN_ARTIFACTORY_KEYS = {"url", "token", "verify_ssl", "timeout"}
KNOWN_DEFAULTS_KEYS = {"project", "repository", "cleanup_policy"}
PROJECT_SETTINGS_KEYS = {
    "display_name",
    "description",
    "admin_privileges",
    "storage_quota_bytes",
}
PROJECT_SECTION_KEYS = {"repositories", "members", "cleanup_policies", "identity_mappings"}
KNOWN_PLATFORM_KEYS = {"environments", "roles", "groups", "settings", "oidc"}
KNOWN_OIDC_KEYS = {"issuer_url", "description", "audience", "token_issuer"}
KNOWN_IDENTITY_MAPPING_KEYS = {"description", "priority", "claims", "roles", "username", "audience", "expires_in"}
# A fixed list on purpose: the same Artifactory configuration also holds
# repositories, LDAP and backups, which must not be reachable from here.
PLATFORM_SETTINGS: dict[str, type | dict[str, type]] = {
    "file_upload_max_size_mb": int,
    "trashcan_config": {"enabled": bool, "retention_period_days": int},
}
# Each of these grants rights on the whole instance; literal booleans only.
GROUP_FLAG_KEYS = {
    "admin_privileges",
    "auto_join",
    "reports_manager",
    "watch_manager",
    "policy_manager",
    "policy_viewer",
    "manage_resources",
    "manage_webhook",
}
KNOWN_GROUP_KEYS = GROUP_FLAG_KEYS | {"description", "import_from_ldap"}
KNOWN_ROLE_KEYS = {"description", "environments", "actions"}
ENVIRONMENT_NAME_MAX_LENGTH = 32
# Starts with a letter; letters, digits and hyphens (what Artifactory accepts).
ENVIRONMENT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")

REPOSITORY_KEY_MAX_LENGTH = 64

# 2-32 chars, lowercase alphanumeric plus hyphens, starting with a letter.
PROJECT_KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")

# $VAR or ${VAR} (POSIX-style names); $$ is a literal dollar sign. The final
# bare '${' alternative catches malformed references (missing closing brace,
# invalid name) so they error instead of passing through as literal text.
ENV_VAR_RE = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|\$\{")


@dataclass
class ArtifactorySettings:
    url: str
    token: str
    verify_ssl: bool = True
    timeout: int = 30


@dataclass
class ProjectConfig:
    key: str
    settings: dict
    sections: dict


@dataclass
class Config:
    artifactory: ArtifactorySettings
    projects: dict[str, ProjectConfig]
    enforce_projects: bool = False
    # "environments", "roles", "groups", "settings" and "oidc", each key only
    # when configured. None when there is no platform key.
    platform: dict | None = None


def load_config(path: str | Path) -> Config:
    path = Path(path)
    raw = _load_yaml_mapping(path)
    # Substituted separately because it is consumed here, before the
    # substitution pass over the merged config.
    include = _substitute_env(raw.pop("include_projects", None))
    if include is not None:
        _merge_included_projects(raw, include, path)
    return parse_config(_substitute_env(raw))


def _substitute_env(value):
    """Replace $VAR / ${VAR} references in string values with the value of
    that environment variable (typically a CI variable holding a secret,
    such as a remote repository password). Strict by design: an unset
    variable aborts the run, because an empty credential applied to
    Artifactory would be hard to notice. $$ escapes a literal dollar."""
    if isinstance(value, str):

        def replace(match: re.Match) -> str:
            if match.group(0) == "$$":
                return "$"
            name = match.group(1) or match.group(2)
            if name is None:
                raise ConfigError(
                    f"Malformed environment variable reference in {value!r}: "
                    "expected ${NAME} with a valid name and closing brace "
                    "($$ for a literal dollar)"
                )
            # An empty value is as dangerous as an unset one: it would apply
            # an empty credential.
            if not os.environ.get(name):
                raise ConfigError(
                    f"Environment variable {name!r} referenced in the config "
                    f"(as {match.group(0)!r}) is not set or empty"
                )
            return os.environ[name]

        return ENV_VAR_RE.sub(replace, value)
    if isinstance(value, dict):
        return {key: _substitute_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute_env(item) for item in value]
    return value


def _load_yaml_mapping(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Config file {path} must contain a YAML mapping")
    return raw


def _merge_included_projects(raw: dict, include, config_path: Path) -> None:
    """Load per-team project files (globs relative to the main config file)
    into raw['projects']. Strict by design: a broken or empty team file, a
    pattern matching nothing, or a duplicate project key aborts the whole
    run, because a silently missing project combined with enforce_projects
    would delete it."""
    patterns = [include] if isinstance(include, str) else include
    if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) for p in patterns):
        raise ConfigError("include_projects must be a glob pattern or a list of glob patterns")
    base = config_path.parent
    files: dict[Path, None] = {}
    for pattern in patterns:
        matches = [match for match in sorted(base.glob(pattern)) if match.resolve() != config_path.resolve()]
        if not matches:
            raise ConfigError(f"include_projects pattern {pattern!r} matched no files (relative to {base})")
        files.update(dict.fromkeys(matches))

    main_projects = dict(raw.get("projects") or {})
    sources = {key: str(config_path) for key in main_projects}
    included: dict = {}
    for file in files:
        data = _load_yaml_mapping(file)
        if set(data) != {"projects"} or not isinstance(data["projects"], dict) or not data["projects"]:
            raise ConfigError(
                f"Included file {file} must contain exactly one non-empty "
                "'projects' mapping (other top-level settings belong in the "
                "main config file)"
            )
        for key, cfg in data["projects"].items():
            if key in sources:
                raise ConfigError(f"Project {key!r} is defined in both {sources[key]} and {file}")
            sources[key] = str(file)
            included[key] = cfg
    # Included (team) projects come before the main file's own (platform)
    # projects. The engine creates all projects before any section and
    # reorders projects by their virtual repositories' dependencies, so this
    # only decides the order among independent projects.
    raw["projects"] = {**included, **main_projects}


def parse_config(raw: dict) -> Config:
    _require_known_keys(raw, KNOWN_TOP_LEVEL_KEYS, "top level")
    if "include_projects" in raw:
        raise ConfigError("include_projects is only supported when loading from a config file")

    version = raw.get("config_version")
    if version != SUPPORTED_CONFIG_VERSION:
        raise ConfigError(f"config_version must be {SUPPORTED_CONFIG_VERSION}, got {version!r}")

    artifactory = _parse_artifactory(raw.get("artifactory") or {})
    defaults = _parse_defaults(raw.get("defaults") or {})
    enforce_projects = raw.get("enforce_projects", False)
    # Strict on purpose: env var substitution always produces strings, and
    # bool("false") is True, which would silently enable mass deletion.
    if not isinstance(enforce_projects, bool):
        raise ConfigError(
            f"enforce_projects must be true or false, got {enforce_projects!r} "
            "(environment variable substitution produces strings, which are "
            "not accepted here)"
        )

    projects_raw = raw.get("projects") or {}
    if not isinstance(projects_raw, dict):
        raise ConfigError("'projects' must be a mapping of project key to settings")
    if enforce_projects and not projects_raw:
        raise ConfigError(
            "enforce_projects is true but no projects are defined; this would delete every project on the instance"
        )

    projects = {key: _parse_project(key, cfg or {}, defaults) for key, cfg in projects_raw.items()}
    _add_internal_remotes(projects, defaults)
    return Config(
        artifactory=artifactory,
        projects=projects,
        enforce_projects=enforce_projects,
        platform=_parse_platform(raw["platform"]) if raw.get("platform") is not None else None,
    )


def _parse_artifactory(section: dict) -> ArtifactorySettings:
    if not isinstance(section, dict):
        raise ConfigError("'artifactory' must be a mapping")
    _require_known_keys(section, KNOWN_ARTIFACTORY_KEYS, "artifactory")
    url = os.environ.get("ARTIFACTORY_URL") or section.get("url")
    token = os.environ.get("ARTIFACTORY_TOKEN") or section.get("token")
    if not url:
        raise ConfigError("Artifactory URL missing: set artifactory.url or ARTIFACTORY_URL")
    if not token:
        raise ConfigError(
            "Token missing: set an access token (reference or identity) via artifactory.token or ARTIFACTORY_TOKEN"
        )
    return ArtifactorySettings(
        url=url,
        token=token,
        verify_ssl=bool(section.get("verify_ssl", True)),
        timeout=int(section.get("timeout", 30)),
    )


def _parse_defaults(section: dict) -> dict:
    if not isinstance(section, dict):
        raise ConfigError("'defaults' must be a mapping")
    _require_known_keys(section, KNOWN_DEFAULTS_KEYS, "defaults")
    for key, value in section.items():
        if not isinstance(value, dict):
            raise ConfigError(f"defaults.{key} must be a mapping")
    return section


def _parse_platform(section: dict) -> dict:
    if not isinstance(section, dict):
        raise ConfigError("'platform' must be a mapping")
    if "enforce" in section:
        raise ConfigError(
            "platform does not support 'enforce': nothing under platform is ever deleted; "
            "removing an entry from the config only stops managing it"
        )
    _require_known_keys(section, KNOWN_PLATFORM_KEYS, "platform")
    platform: dict = {}
    if "environments" in section:
        platform["environments"] = _require_environments(section["environments"], "platform.environments")
        if "enforce" in platform["environments"]:
            raise ConfigError("platform.environments does not support 'enforce': environments are never deleted")
    if "roles" in section:
        roles = section["roles"]
        if not isinstance(roles, dict) or not roles:
            raise ConfigError("platform.roles must be a non-empty mapping of role name to settings")
        seen: dict[str, str] = {}
        for name, spec in roles.items():
            where = f"platform.roles.{name}"
            if not isinstance(name, str) or not name.strip():
                raise ConfigError(f"{where}: a role name must be a non-empty string")
            if name == "enforce":
                raise ConfigError("platform.roles does not support 'enforce': roles are never deleted")
            # Artifactory looks roles up ignoring case.
            if name.casefold() in seen:
                raise ConfigError(
                    f"platform.roles lists {seen[name.casefold()]!r} and {name!r}, which are the same role"
                )
            seen[name.casefold()] = name
            if not isinstance(spec, dict):
                raise ConfigError(f"{where} must be a mapping")
            _require_known_keys(spec, KNOWN_ROLE_KEYS, where)
            if "description" in spec and not isinstance(spec["description"], str):
                raise ConfigError(f"{where}.description must be a string")
            if "environments" in spec:
                _require_environments(spec["environments"], f"{where}.environments")
            if "actions" in spec:
                _require_string_list(spec["actions"], f"{where}.actions")
        platform["roles"] = roles
    if "groups" in section:
        platform["groups"] = _parse_platform_groups(section["groups"])
    if "settings" in section:
        platform["settings"] = _parse_platform_settings(section["settings"])
    if "oidc" in section:
        platform["oidc"] = _parse_platform_oidc(section["oidc"])
    return platform


def _parse_platform_oidc(integrations) -> dict:
    if not isinstance(integrations, dict) or not integrations:
        raise ConfigError("platform.oidc must be a non-empty mapping of integration name to settings")
    for name, spec in integrations.items():
        where = f"platform.oidc.{name}"
        if name == "enforce":
            raise ConfigError("platform.oidc does not support 'enforce': OIDC integrations are never deleted")
        _require_oidc_name(name, where, "an integration name")
        if not isinstance(spec, dict) or not spec:
            raise ConfigError(f"{where} must be a mapping with at least one setting")
        _require_known_keys(spec, KNOWN_OIDC_KEYS, where)
        for key, value in spec.items():
            if not isinstance(value, str) or not (value or key == "description"):
                raise ConfigError(f"{where}.{key} must be a {'' if key == 'description' else 'non-empty '}string")
    return integrations


def _require_oidc_name(name, where: str, what: str) -> None:
    # '/' separates integration and mapping in the entity names.
    if not isinstance(name, str) or not name.strip() or "/" in name:
        raise ConfigError(f"{where}: {what} must be a non-empty string without '/'")


def _parse_identity_mappings(project_key: str, section) -> dict:
    where = f"{project_key}.identity_mappings"
    if not isinstance(section, dict):
        raise ConfigError(f"{where} must be a mapping")
    for provider, mappings in section.items():
        if provider == "enforce":
            continue
        _require_oidc_name(provider, f"{where}.{provider}", "an integration name")
        if not isinstance(mappings, dict) or not mappings:
            raise ConfigError(f"{where}.{provider} must be a non-empty mapping of mapping name to settings")
        for name, spec in mappings.items():
            at = f"{where}.{provider}.{name}"
            _require_oidc_name(name, at, "a mapping name")
            if not isinstance(spec, dict):
                raise ConfigError(f"{at} must be a mapping")
            _require_known_keys(spec, KNOWN_IDENTITY_MAPPING_KEYS, at)
            # Without claims every token of the integration would match.
            claims = spec.get("claims")
            if not isinstance(claims, dict) or not claims or not all(isinstance(claim, str) for claim in claims):
                raise ConfigError(f"{at}.claims must be a non-empty mapping of claim name to value")
            for claim, value in claims.items():
                if value is None or value == "":
                    raise ConfigError(f"{at}.claims.{claim} has no value")
            for role in _require_string_list(spec.get("roles"), f"{at}.roles"):
                # They would break out of the quoted role list of the token scope.
                if '"' in role or "," in role:
                    raise ConfigError(f"{at}.roles: role name {role!r} must not contain '\"' or ','")
            for key in ("priority", "expires_in"):
                value = spec.get(key, 1)
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise ConfigError(f"{at}.{key} must be a whole number of 1 or more, got {value!r}")
            for key in ("description", "username", "audience"):
                value = spec.get(key, "-")
                if not isinstance(value, str) or not (value or key == "description"):
                    raise ConfigError(f"{at}.{key} must be a {'' if key == 'description' else 'non-empty '}string")
    return section


def _parse_platform_settings(settings) -> dict:
    """Returns the settings flattened: 'trashcan_config.enabled' -> value."""
    if not isinstance(settings, dict) or not settings:
        raise ConfigError("platform.settings must be a non-empty mapping")
    _require_known_keys(settings, set(PLATFORM_SETTINGS), "platform.settings")
    flat: dict = {}
    for key, value in settings.items():
        expected = PLATFORM_SETTINGS[key]
        if isinstance(expected, dict):
            if not isinstance(value, dict) or not value:
                raise ConfigError(f"platform.settings.{key} must be a non-empty mapping")
            _require_known_keys(value, set(expected), f"platform.settings.{key}")
            for sub_key, sub_value in value.items():
                flat[f"{key}.{sub_key}"] = _require_setting(sub_value, expected[sub_key], f"{key}.{sub_key}")
        else:
            flat[key] = _require_setting(value, expected, key)
    return flat


def _require_setting(value, expected: type, name: str):
    where = f"platform.settings.{name}"
    # Strict on purpose: env var substitution always produces strings, and
    # bool("false") is True.
    if expected is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false, got {value!r}")
    elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
        # Artifactory itself accepts a negative number.
        raise ConfigError(f"{where} must be a whole number of 0 or more, got {value!r}")
    return value


def _parse_platform_groups(groups) -> dict:
    if not isinstance(groups, dict) or not groups:
        raise ConfigError("platform.groups must be a non-empty mapping of group name to settings")
    for name, spec in groups.items():
        where = f"platform.groups.{name}"
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where}: a group name must be a non-empty string")
        if name == "enforce":
            raise ConfigError("platform.groups does not support 'enforce': groups are never deleted")
        if name != name.lower():
            raise ConfigError(f"{where}: group names must be lowercase (Artifactory normalizes names to lowercase)")
        if not isinstance(spec, dict) or not spec:
            raise ConfigError(f"{where} must be a mapping with at least one setting")
        _require_known_keys(spec, KNOWN_GROUP_KEYS, where)
        for key, value in spec.items():
            # Strict on purpose: env var substitution always produces strings,
            # and bool("false") is True, which would silently grant the right.
            if key in GROUP_FLAG_KEYS and not isinstance(value, bool):
                raise ConfigError(f"{where}.{key} must be true or false, got {value!r}")
            if key == "auto_join" and value and spec.get("admin_privileges") is True:
                raise ConfigError(
                    f"{where} has both 'auto_join' and 'admin_privileges': every new user would become "
                    "a platform administrator"
                )
            if key == "description" and not isinstance(value, str):
                raise ConfigError(f"{where}.description must be a string")
            if key == "import_from_ldap" and (not isinstance(value, str) or not value):
                raise ConfigError(f"{where}.import_from_ldap must be the name of an LDAP group setting")
    return groups


def _require_environments(value, where: str) -> list[str]:
    names = _require_string_list(value, where)
    seen: dict[str, str] = {}
    for name in names:
        if len(name) > ENVIRONMENT_NAME_MAX_LENGTH:
            raise ConfigError(
                f"{where}: environment name {name!r} is longer than {ENVIRONMENT_NAME_MAX_LENGTH} characters"
            )
        if not ENVIRONMENT_NAME_RE.match(name):
            raise ConfigError(
                f"{where}: environment name {name!r} must start with a letter and contain only letters, "
                "digits and hyphens"
            )
        # Artifactory treats environment names as case-insensitive.
        if name.casefold() in seen:
            raise ConfigError(f"{where} lists {seen[name.casefold()]!r} and {name!r}, which are the same environment")
        seen[name.casefold()] = name
    return names


def _require_string_list(value, where: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(f"{where} must be a non-empty list of strings")
    return value


def _parse_project(key: str, cfg: dict, defaults: dict) -> ProjectConfig:
    if not PROJECT_KEY_RE.match(key):
        raise ConfigError(
            f"Invalid project key {key!r}: must be 2-32 chars, lowercase "
            "alphanumeric or hyphens, starting with a letter"
        )
    if not isinstance(cfg, dict):
        raise ConfigError(f"Project {key!r} must be a mapping")
    _require_known_keys(cfg, PROJECT_SETTINGS_KEYS | PROJECT_SECTION_KEYS, f"project {key!r}")

    settings = deep_merge(
        defaults.get("project", {}),
        {k: v for k, v in cfg.items() if k in PROJECT_SETTINGS_KEYS},
    )

    sections: dict = {}
    for section_name, entity_defaults_key in (
        ("repositories", "repository"),
        ("cleanup_policies", "cleanup_policy"),
    ):
        section = cfg.get(section_name)
        if section is None:
            continue
        if not isinstance(section, dict):
            raise ConfigError(f"{key}.{section_name} must be a mapping")
        if section_name == "repositories" and "generate" in section:
            section = _expand_generated_repositories(key, dict(section))
        if section_name == "cleanup_policies" and "generate" in section:
            section = _expand_generated_cleanup_policies(key, dict(section))
        entity_defaults = defaults.get(entity_defaults_key, {})
        merged = {}
        for entity_name, spec in section.items():
            if entity_name == "enforce":
                merged[entity_name] = spec
                continue
            if not isinstance(spec, dict):
                raise ConfigError(f"{key}.{section_name}.{entity_name} must be a mapping")
            merged[entity_name] = deep_merge(entity_defaults, spec)
        sections[section_name] = merged

    members = cfg.get("members")
    if members is not None:
        if not isinstance(members, dict):
            raise ConfigError(f"{key}.members must be a mapping")
        unknown = set(members) - {"enforce", "users", "groups"}
        if unknown:
            raise ConfigError(
                f"Unknown keys in {key}.members: {', '.join(sorted(unknown))} (expected 'users', 'groups' or 'enforce')"
            )
        for kind in ("users", "groups"):
            if kind in members and not isinstance(members[kind], dict):
                raise ConfigError(f"{key}.members.{kind} must be a mapping of name to settings, not a list")
        sections["members"] = members

    if cfg.get("identity_mappings") is not None:
        sections["identity_mappings"] = _parse_identity_mappings(key, cfg["identity_mappings"])

    return ProjectConfig(key=key, settings=settings, sections=sections)


def _expand_generated_repositories(project_key: str, section: dict) -> dict:
    """Expand 'generate' into concrete local repositories following the JFrog
    naming convention <team>-<tech>-<maturity>-local, one per combination of
    package type and maturity. The maturity maps to the repository's
    environment (dev -> DEV, prod -> PROD). Explicitly listed repositories
    with the same key override the generated spec."""
    generate = section.pop("generate")
    if not isinstance(generate, dict):
        raise ConfigError(f"{project_key}.repositories.generate must be a mapping")
    _require_known_keys(
        generate,
        {"package_types", "maturities"},
        f"{project_key}.repositories.generate",
    )
    package_types = _require_lowercase_list(
        generate.get("package_types"), f"{project_key}.repositories.generate.package_types"
    )
    maturities = _require_lowercase_list(generate.get("maturities"), f"{project_key}.repositories.generate.maturities")

    explicit_keys = set(section)
    generated_keys: set[str] = set()
    for package_type in package_types:
        for maturity in maturities:
            repo_key = f"{project_key}-{package_type}-{maturity}-local"
            if repo_key in generated_keys:
                raise ConfigError(
                    f"{project_key}.repositories.generate produces the key "
                    f"{repo_key!r} twice; rename a package type or maturity"
                )
            generated_keys.add(repo_key)
            generated = {
                "type": "local",
                "package_type": package_type,
                "environments": [maturity.upper()],
            }
            if repo_key in explicit_keys:
                explicit = section[repo_key]
                if not isinstance(explicit, dict):
                    raise ConfigError(f"{project_key}.repositories.{repo_key} must be a mapping")
                generated = deep_merge(generated, explicit)
            section[repo_key] = generated
    return section


def _add_internal_remotes(projects: dict[str, ProjectConfig], defaults: dict) -> None:
    """A repository shared with 'project_aware: true' is reached by a target
    project through an internal remote of its own. That remote is added to
    every target project in the config as <target>-<shared repo key>, so the
    share is configured in one place. An explicitly listed repository with
    the same key overrides the generated spec. A malformed share_with is
    skipped here; the repositories processor reports it."""
    generated: list[tuple[str, str, dict]] = []
    for owner in projects.values():
        for repo_key, spec in (owner.sections.get("repositories") or {}).items():
            share = spec.get("share_with") if isinstance(spec, dict) else None
            if not isinstance(share, dict) or share.get("project_aware") is not True:
                continue
            targets = list(projects) if share.get("all") is True else share.get("projects")
            if not isinstance(targets, list):
                continue
            for target in targets:
                if target == owner.key or not isinstance(target, str) or target not in projects:
                    continue
                remote = {
                    "type": "remote",
                    "package_type": spec.get("package_type"),
                    "project_scoped_read_upstream": True,
                    "upstream_repo_key": repo_key,
                }
                key = f"{target}-{repo_key}"
                if len(key) > REPOSITORY_KEY_MAX_LENGTH:
                    raise ConfigError(
                        f"{owner.key}.repositories.{repo_key}.share_with: the internal remote {key!r} for project "
                        f"{target!r} is longer than {REPOSITORY_KEY_MAX_LENGTH} characters"
                    )
                generated.append((target, key, remote))
    internal_keys = {key for _, key, _ in generated}
    # An enforce without entities stays empty, so the processor still
    # refuses it instead of deleting every repository of the project.
    refused = {
        key
        for key, project in projects.items()
        if set(project.sections.get("repositories") or {}) == {"enforce"}
        and project.sections["repositories"]["enforce"] is not False
    }
    for target, key, remote in generated:
        # An internal remote cannot be shared on itself, so it is no owner.
        if remote["upstream_repo_key"] in internal_keys or target in refused:
            continue
        section = projects[target].sections.setdefault("repositories", {})
        explicit = section.get(key)
        base = explicit if isinstance(explicit, dict) else defaults.get("repository", {})
        section[key] = deep_merge({k: v for k, v in base.items() if k != "share_with"}, remote)


def _expand_generated_cleanup_policies(project_key: str, section: dict) -> dict:
    """Expand 'generate' into concrete cleanup policies: one policy per
    combination of package type and rule, named <packageType>-<ruleName>
    (the project key prefix is added by the processor). Each rule targets
    the generated repository of its maturity
    (<project>-<packageType>-<maturity>-local). Explicitly listed policies
    with the same key override the generated spec."""
    generate = section.pop("generate")
    if not isinstance(generate, dict):
        raise ConfigError(f"{project_key}.cleanup_policies.generate must be a mapping")
    _require_known_keys(
        generate,
        {"package_types", "rules"},
        f"{project_key}.cleanup_policies.generate",
    )
    package_types = _require_lowercase_list(
        generate.get("package_types"), f"{project_key}.cleanup_policies.generate.package_types"
    )
    rules = generate.get("rules")
    if not isinstance(rules, dict) or not rules:
        raise ConfigError(
            f"{project_key}.cleanup_policies.generate.rules must be a non-empty mapping of rule name to policy settings"
        )

    explicit_keys = set(section)
    generated_keys: set[str] = set()
    for rule_name, rule in rules.items():
        if not isinstance(rule, dict):
            raise ConfigError(f"{project_key}.cleanup_policies.generate.rules.{rule_name} must be a mapping")
        maturity = rule.get("maturity")
        if not isinstance(maturity, str) or maturity != maturity.lower():
            raise ConfigError(
                f"{project_key}.cleanup_policies.generate.rules.{rule_name} needs "
                "'maturity: <lowercase maturity>' to select the target repository"
            )
        rule_spec = {k: v for k, v in rule.items() if k != "maturity"}
        for package_type in package_types:
            policy_name = f"{package_type}-{rule_name}"
            if policy_name in generated_keys:
                raise ConfigError(
                    f"{project_key}.cleanup_policies.generate produces the key "
                    f"{policy_name!r} twice; rename a package type or rule"
                )
            generated_keys.add(policy_name)
            base = {
                "search_criteria": {
                    "package_types": [package_type],
                    "repos": [f"{project_key}-{package_type}-{maturity}-local"],
                    "included_packages": ["**"],
                }
            }
            generated = deep_merge(base, rule_spec)
            # An explicit entry overrides the generated spec; both the plain
            # '<tech>-<ruleName>' key and the final prefixed policy key work.
            explicit = None
            if policy_name in explicit_keys:
                explicit = section[policy_name]
            elif (prefixed := f"{project_key}-{policy_name}") in explicit_keys:
                explicit = section.pop(prefixed)
                explicit_keys.discard(prefixed)
            if explicit is not None:
                if not isinstance(explicit, dict):
                    raise ConfigError(f"{project_key}.cleanup_policies.{policy_name} must be a mapping")
                generated = deep_merge(generated, explicit)
            section[policy_name] = generated
    return section


def _require_lowercase_list(value, where: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item == item.lower() for item in value)
    ):
        raise ConfigError(f"{where} must be a non-empty list of lowercase strings")
    return value


def _require_known_keys(mapping: dict, known: set[str], where: str) -> None:
    unknown = set(mapping) - known
    if unknown:
        raise ConfigError(
            f"Unknown keys at {where}: {', '.join(sorted(map(str, unknown)))} "
            f"(expected one of: {', '.join(sorted(known))})"
        )
