# Platform: global environments, roles, groups, settings and OIDC integrations

The top-level `platform` key manages the **global environments** and
**global roles** of the instance, the ones every project shares, and the
instance-wide settings of **groups**, such as admin privileges, a few
**general settings** of the instance and its **OIDC integrations**:

```yaml
platform:
  environments: [EXTERNAL]
  roles:
    Viewer:                       # predefined: only the listed fields are managed
      environments: [DEV, PROD]
    Remote Cache User:            # unknown role: created as a custom global role
      description: "Read and cache through shared remotes"
      environments: [EXTERNAL]
      actions: [READ_REPOSITORY, DEPLOY_CACHE_REPOSITORY]
  groups:
    platform-admins:
      import_from_ldap: corporate-ldap-groups
      admin_privileges: true
  settings:
    file_upload_max_size_mb: 100
    trashcan_config:
      enabled: true
      retention_period_days: 14
  oidc:
    gitlab:
      issuer_url: https://gitlab.example.com
```

`platform` belongs in the main config file; a
[team file](../configuration.md#one-config-file-per-team) that contains it
is rejected.

## Environments

`environments` lists the global environments that must exist. A missing one
is created; `DEV` and `PROD` always exist and need not be listed. A name is
at most 32 characters, starts with a letter and contains only letters,
digits and hyphens. Artifactory treats names as case-insensitive, so
`EXTERNAL` and `external` are the same environment; it keeps the casing the
environment was created with.

## Roles

Each key under `roles` is the name of a global role:

| Field | Meaning |
|---|---|
| `environments` | The environments in which the role's actions apply |
| `actions` | The actions the role grants, as the REST API names them (`READ_REPOSITORY`, `DEPLOY_CACHE_REPOSITORY`, ...) |
| `description` | Free text |

- A role that **exists** (predefined or custom) is updated. Only the fields
  you list are compared and changed; the others keep their current value.
  A listed `environments` or `actions` is authoritative for that field:
  entries not in your list are removed from the role.
- A role that **does not exist** is created as a custom global role. It
  needs both `environments` and `actions`.
- A role has one list of actions for all of its environments. Different
  rights per environment take several roles on the same member, as in the
  [recommended setup](repositories.md#recommended-setup-a-platform-owned-project-for-central-repositories).
- Lists are compared ignoring order, environment names also ignoring case.
- Action names are passed to Artifactory as they are. `GET
  /access/api/v1/roles` shows the names your version knows, with the
  actions of every existing role.

Every change names each environment and action it adds (`+`) and removes
(`-`), in a dry-run too, so a right that is taken away is always visible:

```
INFO * Processing platform
INFO ➕ CREATE platform/environments/EXTERNAL
INFO ✏️ UPDATE platform/roles/Viewer (environments: +PROD)
INFO ➕ CREATE platform/roles/Remote Cache User (environments: +EXTERNAL; actions: +DEPLOY_CACHE_REPOSITORY +READ_REPOSITORY)
```

## Groups

Each key under `groups` is the name of a group (lowercase, as Artifactory
stores it):

| Field | Meaning |
|---|---|
| `admin_privileges` | Members of the group are platform administrators |
| `auto_join` | New users are added to the group automatically |
| `reports_manager`, `watch_manager`, `policy_manager`, `policy_viewer`, `manage_resources`, `manage_webhook` | The other platform-wide rights of a group (Artifactory >= 7.128.0) |
| `description` | Free text |
| `import_from_ldap` | Name of the LDAP group setting to import the group from when it does not exist |

- A group that **exists** is updated. Only the fields you list are compared
  and changed; `admin_privileges: false` takes the right away.
- A group that **does not exist** is imported from LDAP when
  `import_from_ldap` is set, with the listed settings. Without it the
  change fails.
- The rights only accept a literal `true` or `false`, not a value from an
  [environment variable](../configuration.md#environment-variables).
- `auto_join` together with `admin_privileges` is rejected: every new user
  would become a platform administrator.
- After a change ArtiForm reads the group back; a setting that Artifactory
  accepted but did not apply fails the change.

These rights apply to the whole instance, which is why they are set here
and not under the [`members`](members.md) of a project: a team file cannot
contain `platform`, so a team cannot make its own group administrator. A
group listed here can still be given project roles under `members`; the
platform is processed first, so `members` finds the group already there.
With a `--project` filter the platform is skipped, so keep
`import_from_ldap` on the `members` entry as well.

## Settings

`settings` manages general settings of the instance:

| Setting | In the UI | Value |
|---|---|---|
| `file_upload_max_size_mb` | File Upload in UI Max Size (MB) | Whole number, `0` for no limit |
| `trashcan_config.enabled` | Enable Trash Can | `true` or `false` |
| `trashcan_config.retention_period_days` | Trash Can retention period (days) | Whole number |

Only the settings you list are compared and changed, each on its own:

```
INFO ✏️ UPDATE platform/settings/trashcan_config.retention_period_days (14 -> 30)
```

The values only accept a literal number or boolean, not a value from an
[environment variable](../configuration.md#environment-variables).

## OIDC integrations

Each key under `oidc` is the name of an OIDC integration, which lets
pipelines of that provider exchange their own ID token for a short-lived
Artifactory token:

```yaml
platform:
  oidc:
    gitlab:
      issuer_url: https://gitlab.example.com
    jenkins:
      description: "Jenkins controller"
      issuer_url: https://jenkins.example.com/oidc
      audience: artifactory
```

| Field | In the UI | Meaning |
|---|---|---|
| `issuer_url` | Provider URL | Must match the URL in the provider's OpenID configuration |
| `audience` | Audience | Must match the audience the provider puts in its tokens |
| `token_issuer` | Token Issuer | Only when the issuer in the tokens differs from `issuer_url` |
| `description` | Description | Free text |

- An integration that **does not exist** is created with the provider type
  *Generic OpenID Connect*, which covers GitLab and Jenkins. It needs
  `issuer_url`.
- An integration that **exists** is updated. Only the fields you list are
  compared and changed; its provider type is left as it is.
- Which pipeline gets which rights is set per project, under
  [`identity_mappings`](identity_mappings.md).

## Order and failures

The platform is processed first: environments, then roles, then groups,
settings and OIDC integrations, then the projects. If any platform change fails, **no project is processed** and
`enforce_projects` does not run; the run still logs its summary and exits
with code 2. A repository moved to an environment that no role covers yet
would take access away from every team, so the projects wait until the
platform is right. A dry-run behaves the same.

These are reported as failed changes, in a dry-run too:

- a role that uses an environment that neither exists in Artifactory nor is
  listed in `platform.environments`,
- a new role without `environments` or without `actions`,
- a group that does not exist and has no `import_from_ldap`,
- a new OIDC integration without `issuer_url`,
- any change to `Project Admin`, which Artifactory does not allow; that
  role always has every environment and action.

With a `--project` filter the platform is skipped (and logged as such):
these settings affect every project, not only the filtered ones.

## Known behaviors

- Nothing under `platform` is ever deleted and there is no `enforce` for
  it. Removing an entry from the config only stops managing it; a setting
  keeps the value it has.
- Artifactory replaces a role as a whole on update, so ArtiForm reads the
  role first and sends it back complete with your fields on top.
- A role only accepts an environment in its exact casing. ArtiForm sends
  the casing Artifactory has, whatever the casing in your config.
- The description of a predefined role cannot be changed, and neither can
  the actions of some predefined roles (`Viewer`, for example); Artifactory
  rejects the change, which fails it.
- Settings are read from and written to the Artifactory configuration
  (`/artifactory/api/system/configuration`), which exists on self-hosted
  instances only. Artifactory counts every write as a new revision of that
  configuration, so ArtiForm only sends a setting whose value differs.
- Environments and roles require Artifactory >= 7.53.1, groups >= 7.49.3.
- OIDC integrations require an Enterprise X or Enterprise+ license. They
  were built from the JFrog documentation and not yet run against a
  licensed Artifactory; see
  [identity mappings](identity_mappings.md#known-behaviors).
