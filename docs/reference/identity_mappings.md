# Identity mappings

The `identity_mappings` section manages which pipelines get which roles in
the project. A pipeline hands Artifactory the ID token of its CI system; an
identity mapping whose claims match that token gives it a short-lived
Artifactory token with the mapped project roles, so no secret is stored in
the CI system.

Mappings are grouped per [OIDC integration](platform.md#oidc-integrations):

```yaml
identity_mappings:
  enforce: true            # mappings of this project not listed here are removed
  gitlab:                  # name of the OIDC integration
    team-x-build:
      priority: 2
      claims:
        namespace_path: team-x
      username: team-x-ci
      roles: [Developer]
    team-x-promote:
      description: "Protected branches and tags only"
      priority: 1
      claims:
        namespace_path: team-x
        ref_protected: "true"
      username: team-x-release
      roles: [Release Manager]
```

| Field | Meaning |
|---|---|
| `claims` | The claims a token must have, as the provider names them. Required. Every listed claim must match; Artifactory supports wildcards (`team-x/*`) and a list of values |
| `roles` | The project roles the token gets, as under [`members`](members.md). Required |
| `priority` | Which mapping wins when several match: the lowest number. Whole number from 1 |
| `description` | Free text |
| `username` | User name the token is issued for |
| `audience` | The JFrog services the token is valid for |
| `expires_in` | Lifetime of the token in seconds |

- A mapping that **does not exist** in the project is created; an existing
  one is updated. Only the fields you list are compared and changed, except
  `claims` and `roles`, which are always authoritative: a claim or role not
  in your list is removed from the mapping.
- The roles apply to this project only. ArtiForm writes them as the token
  scope `applied-permissions/roles:<project>:"<role>",...`; a mapping whose
  scope names another project is rewritten.
- Every create and update shows the roles and claims in full, in a dry-run
  too:

  ```
  INFO ➕ CREATE team-x/identity_mappings/gitlab/team-x-promote (roles: ['Release Manager']; claims: {'namespace_path': 'team-x', 'ref_protected': 'true'})
  ```

- `claims` is required and may not be empty, and neither may a claim's
  value: without claims every token of the integration would match.
- `priority` and `expires_in` only accept a literal number, not a value
  from an [environment variable](../configuration.md#environment-variables).

## Build and promote

Two mappings per project is the usual setup: a broad one for building and
a strict one for promoting, as in the example above. Give the strict one
the lower `priority` number so it wins for a token that matches both, and
restrict it with a claim the pipeline author cannot set, such as GitLab's
`ref_protected`.

## Known behaviors

- The OIDC integration must exist: create it under
  [`platform.oidc`](platform.md#oidc-integrations), which is processed
  before the projects. A mapping for a missing integration fails on apply.
  With a `--project` filter the platform is skipped.
- ArtiForm only sees mappings that Artifactory reports as belonging to the
  project. `enforce: true` therefore never removes a global mapping or a
  mapping of another project, and it also removes the project's mappings
  under an integration that is no longer listed in the section.
- Start mapping names with the project key, as in the examples. The JFrog
  documentation does not say whether two projects can use the same name
  under one integration; if they cannot, the second create fails.
- After a create ArtiForm reads the mapping back. A mapping that Artifactory
  did not put in the scope of the project is removed again and fails the
  change.
- Project-scoped identity mappings require Artifactory >= 7.94 with an
  Enterprise X or Enterprise+ license.
- This section was built from the JFrog documentation and not yet run
  against a licensed Artifactory. JFrog's own sources differ on whether
  `username` is required (set it to be safe) and on how the project of a
  mapping is passed; ArtiForm sends the project both ways.
