# Platform: global environments and roles

The top-level `platform` key manages the **global environments** and
**global roles** of the instance, the ones every project shares:

```yaml
platform:
  environments: [EXTERNAL]
  roles:
    Developer:                    # predefined: only the listed fields are managed
      environments: [DEV, EXTERNAL]
    Remote Cache User:            # unknown role: created as a custom global role
      description: "Read and cache through shared remotes"
      environments: [EXTERNAL]
      actions: [READ_REPOSITORY, DEPLOY_CACHE_REPOSITORY]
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
- Lists are compared ignoring order, environment names also ignoring case.
- Action names are passed to Artifactory as they are. `GET
  /access/api/v1/roles` shows the names your version knows, with the
  actions of every existing role.

Every change names each environment and action it adds (`+`) and removes
(`-`), in a dry-run too, so a right that is taken away is always visible:

```
INFO * Processing platform
INFO ➕ CREATE platform/environments/EXTERNAL
INFO ✏️ UPDATE platform/roles/Developer (environments: +EXTERNAL)
INFO ➕ CREATE platform/roles/Remote Cache User (environments: +EXTERNAL; actions: +DEPLOY_CACHE_REPOSITORY +READ_REPOSITORY)
```

## Order and failures

The platform is processed first: environments, then roles, then the
projects. If any platform change fails, **no project is processed** and
`enforce_projects` does not run; the run still logs its summary and exits
with code 2. A repository moved to an environment that no role covers yet
would take access away from every team, so the projects wait until the
platform is right. A dry-run behaves the same.

These are reported as failed changes, in a dry-run too:

- a role that uses an environment that neither exists in Artifactory nor is
  listed in `platform.environments`,
- a new role without `environments` or without `actions`,
- any change to `Project Admin`, which Artifactory does not allow; that
  role always has every environment and action.

With a `--project` filter the platform is skipped (and logged as such):
these settings affect every project, not only the filtered ones.

## Known behaviors

- Nothing under `platform` is ever deleted and there is no `enforce` for
  it. Removing an environment or role from the config only stops managing
  it.
- Artifactory replaces a role as a whole on update, so ArtiForm reads the
  role first and sends it back complete with your fields on top.
- A role only accepts an environment in its exact casing. ArtiForm sends
  the casing Artifactory has, whatever the casing in your config.
- The description of a predefined role cannot be changed, and neither can
  the actions of some predefined roles (`Viewer`, for example); Artifactory
  rejects the change, which fails it.
- Requires Artifactory >= 7.53.1.
