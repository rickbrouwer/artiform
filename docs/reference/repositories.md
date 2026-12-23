# Repositories

The `repositories` section of a project manages the repositories assigned to
it. Repository keys must start with `<projectKey>-` (Artifactory requires
the prefix).

Entities are passed through to the
[repository configuration REST API](https://jfrog.com/help/r/jfrog-rest-apis/repository-configuration-json),
so **any field the API supports works**. Write fields in `snake_case`;
ArtiForm converts to the API's camelCase. Three special keys exist: `type`
maps to `rclass`, `share_with` is reserved for
[sharing](#sharing-repositories-with-other-projects) and `xray` for the
[Xray indexing configuration](#xray-indexing-and-retention).

## Common fields

```yaml
repositories:
  enforce: true                      # see docs/enforce.md

  team-x-maven-dev-local:
    type: local                      # local | remote | virtual | federated
    package_type: maven              # maven, npm, docker, helmoci, pypi, generic, ...
    environments: [DEV]              # default [DEV] (or defaults.repository)
    description: "Team X snapshots"
    notes: "internal notes, visible in the UI"
    includes_pattern: "com/example/**"  # comma-separated ant-style patterns;
    excludes_pattern: "**/*-tmp/**"  # artifacts must match includes and not excludes
    xray_index: true                 # see "Xray indexing and retention"
    max_unique_snapshots: 10         # maven/gradle/ivy/sbt/nuget/docker

  team-x-docker-remote:
    type: remote
    package_type: docker
    url: https://registry-1.docker.io
    username: $DOCKER_REMOTE_USERNAME    # upstream credentials from CI
    password: $DOCKER_REMOTE_PASSWORD    # variables, see below

  team-x-maven-virtual:
    type: virtual
    package_type: maven
    repositories: [team-x-maven-dev-local, team-x-maven-prod-local]
    default_deployment_repo: team-x-maven-dev-local
```

A local, remote or federated repository that gets no `environments` from
its own entry, from `generate` or from `defaults.repository` is placed in
`DEV`, whatever its type. A remote that belongs in another environment (see
the [recommended setup](#recommended-setup-a-platform-owned-project-for-central-repositories))
needs its own `environments` line: `defaults.repository` cannot set it for
the remotes alone, since it merges into every repository.

## Remote repository credentials

Upstream `username`/`password` of a remote are ordinary passthrough fields;
reference them as CI variables via
[environment variable substitution](../configuration.md#environment-variables).

The `password` is write-only in the Artifactory API: a GET returns it
encrypted, never the configured value. ArtiForm therefore excludes its value
from drift detection (and from logs) and sends it along with every create and
update. Adding a password to a repository that had none is detected (shown
masked as `****`), but a rotation of an existing password alone is not; it is
applied the next time the repository is updated for any other reason. Change
another field (e.g. `description`) in the same commit to force it.

## Generated repositories

`generate` expands into one local repository per combination of
`package_types` and `maturities`, named `<projectKey>-<tech>-<maturity>-local`
following the [JFrog naming convention](https://jfrog.com/whitepaper/best-practices-structuring-naming-artifactory-repositories/).
The maturity maps to the repository's environment (`dev` -> `DEV`,
`prod` -> `PROD`).

```yaml
repositories:
  enforce: true
  generate:                  # team-x-<tech>-<maturity>-local per combination
    package_types: [maven, npm, helmoci, docker]
    maturities: [dev, prod]
  team-x-maven-prod-local:   # override one generated repo by its exact key
    xray_index: true
```

Generated repos behave exactly like explicitly listed ones:
`defaults.repository` applies, enforce counts them as managed, and an
explicit entry with the same key overrides fields of the generated spec.

## Ordering

A virtual repository may only include repositories that exist and are
assigned to or shared with its own project, so the order in which
repositories are created matters. ArtiForm derives it from the config,
so you do not have to:

- Within a project, local, remote and federated repositories are created
  in config order first; virtual repositories follow, each after the
  configured repositories it includes (a virtual may include another
  virtual). The order in the YAML, and the position of
  [generated](#generated-repositories) repositories, is irrelevant. Two
  virtuals that include each other are a config error.
- Across projects, a project whose virtuals include repositories of other
  projects is processed after those projects, so their repositories and
  shares exist by then. Projects without such a dependency keep their config
  order. A cycle between projects is logged as a warning and falls back to
  config order; a second run then converges.
- Before any section runs, every project entity is created or updated, so a
  share or a virtual never fails because the other project does not exist
  yet.

The members of a virtual that is about to be created or updated are
validated up front, in dry-run too: a member that does not exist (and is not
defined in the config), that belongs to a project that does not share it
with the virtual's project, or that is defined in another project's config
without a `share_with` covering the virtual's project, is reported as a
failed change for that virtual instead of failing on apply. A member that
another project's config shares with the virtual's project is accepted even
when it does not exist yet, since the same run creates it. A virtual that is
already up to date is never validated, so drift in a member that ArtiForm
does not touch cannot fail the run.

With a `--project` filter only the projects in the run count as "defined in
the config": a share that a filtered-out project would create does not exist,
so the dry-run reports exactly what the apply would hit.

The same repository key defined in two projects is a config error (the key
is global in Artifactory, so the two projects would fight over it); the run
aborts with exit 1 before anything is changed.

## Sharing repositories with other projects

A repository (local or remote only) can be shared with other projects via the
reserved `share_with` key:

```yaml
share_with:
  projects: [team-x, team-y]   # explicit consumers, or:
  all: true                    # every project, including future ones
  read_only: true              # repo-level, not per target
  project_aware: true          # see "Project-aware sharing" below
```

The content of `share_with` is authoritative: shares not listed are removed,
and a local or remote repository without the key has no shares, so removing
`share_with` from the config removes the shares in Artifactory. This does not
depend on [enforce](../enforce.md). Target project members get access
according to their roles in their own project, capped to read-only when
`read_only` is true.

`read_only` defaults to `true` for local and `false` for remote repositories
(see [Notes](#notes)).

### Project-aware sharing

With `project_aware: true` the repository is shared with *project-aware
download requests*: a target project no longer reads the repository itself
but goes through an internal remote of its own, so every request carries
the project it comes from (usage per project, and Curation and Xray policies
per project).

The share is configured in one place. ArtiForm shares the repository and
adds the internal remote to every target project in the config, named
`<target project>-<shared repository key>`:

```yaml
projects:
  shared:
    repositories:
      shared-npm-remote:
        type: remote
        package_type: npm
        url: https://registry.npmjs.org
        share_with:
          projects: [team-x]
          project_aware: true
  team-x:
    repositories:
      # team-x-shared-npm-remote is added by ArtiForm.
      team-x-npm-virtual:
        type: virtual
        package_type: npm
        repositories: [team-x-shared-npm-remote]
```

- The target project is processed after the owner, so one run creates the
  share and the internal remote, whatever the order in the config. Two
  projects that depend on each other (each has an internal remote on the
  other, or the owner has a virtual over repositories of the target) are
  processed in config order and need a second run the first time.
- Clients and virtuals of the target project use the internal remote; a
  virtual that lists the shared repository itself is reported as a failed
  change.
- To change a setting of the internal remote (for example its
  `environments`), list it under its key in the target project with only
  that setting. It inherits `defaults.repository`, except `share_with`.
- With `all: true` the internal remote is added to every other project in
  the config.
- The key of an internal remote may not exceed 64 characters; a longer one
  is a config error.
- Switching an existing share between direct and project-aware recreates
  it (unshare + share).
- An internal remote is a repository of the target project. When the share
  is removed, or is no longer project-aware, the internal remote leaves that
  project's config: it is deleted when the project's `repositories` has
  `enforce: true`, and stays behind (no longer working) otherwise.
- With a `--project` filter, a run of the target project alone fails to
  create the internal remote as long as the owner's share does not exist.

Requirements and limits:

- Artifactory >= 7.174.0, and on a self-managed instance the system property
  `artifactory.project.context.repo.sharing.mode=true`.
- A repository is shared in one way: direct or project-aware, for all its
  target projects.
- A local repository shared project-aware accepts no deploys from the target
  projects, also with `read_only: false`.

### Recommended setup: a platform-owned project for central repositories

With many teams, do not duplicate remotes per team (each duplicate is a
separate cache and upstream connection) and do not let a regular team own a
repo that 50 others consume (team reorganizations then break everyone; only
the owner can delete the repo). Instead define one platform-owned project in
the main config file that owns the central repositories. Its key is your
choice (`shared` and `common` are typical); it becomes the prefix of every
repository in it, so pick it once and keep it short. The examples below use
`shared`:

```yaml
projects:
  shared:
    display_name: "Shared repositories (platform)"
    repositories:
      enforce: true
      # An explicit list documents in Git who consumes a remote.
      shared-docker-remote:
        type: remote
        package_type: docker
        url: https://registry-1.docker.io
        username: $DOCKER_REMOTE_USERNAME
        password: $DOCKER_REMOTE_PASSWORD
        share_with:
          projects: [team-x, team-y]
      shared-gradle-plugins-remote:
        type: remote
        package_type: maven
        url: https://plugins.gradle.org/m2
        share_with:
          projects: [team-x]
```

Prefer an explicit `projects:` list: a project only reaches the remotes it
is listed for, and "who uses this" is reviewable in Git. The price is that
every new project has to be added to each remote it needs. `all: true`
(*Auto share with all projects* in the UI) covers new projects without a
config change, but no project can be left out of it; keep it for a remote
that really is for everyone.

Put the central remotes in an environment of their own, the "External
Stage" pattern of the
[JFrog best practices](https://docs.jfrog.com/projects/docs/projects-setup-best-practices):
people read and cache through the remotes, but only read the internal `DEV`
and `PROD` repositories, so nothing gets there by a manual upload. Fetching
a new artifact through a remote needs a role with Deploy/Cache in the
environment of that remote (see [Notes](#notes)). In `DEV` or `PROD` that
means handing out Deploy/Cache on the teams' own repositories of that
environment as well; in a separate environment the right covers the remotes
and nothing else.

A role has one list of actions, which applies in all of its environments.
"Read in `DEV` and `PROD`, cache in `EXTERNAL`" is therefore two roles on
the same member. [`platform`](platform.md) creates the environment and the
roles:

```yaml
platform:
  environments: [EXTERNAL]
  roles:
    Viewer:                     # read the internal stages
      environments: [DEV, PROD]
    Remote Cache User:          # read and cache through the remotes
      environments: [EXTERNAL]
      actions: [READ_REPOSITORY, DEPLOY_CACHE_REPOSITORY]
    Developer:                  # deploy to DEV
      environments: [DEV]
    Promoter:                   # deploy to PROD
      environments: [PROD]
      actions: [READ_REPOSITORY, DEPLOY_CACHE_REPOSITORY]

projects:
  shared:
    repositories:
      shared-docker-remote:
        environments: [EXTERNAL]
        ...
  team-x:
    members:
      groups:
        team-x-developers:      # people
          roles: [Viewer, Remote Cache User]
      users:
        team-x-ci:              # builds
          roles: [Developer, Viewer, Remote Cache User]
        team-x-release:         # promotes from DEV to PROD
          roles: [Viewer, Promoter]
```

| Member | `DEV` | `PROD` | `EXTERNAL` |
|---|---|---|---|
| People | read | read | read, cache |
| Build identity | read, deploy | read | read, cache |
| Release identity | read | read, deploy | - |

The environments of a predefined role differ per instance, because a
platform admin can change them (`GET /access/api/v1/roles` shows yours). A
listed `environments` is authoritative, so `Developer: [DEV]` also takes
`PROD` away where the role had it.

`Promoter` is enough for a promotion that copies new versions. One that
moves them out of `DEV`, or overwrites a path or tag in `PROD`, needs
`DELETE_OVERWRITE_REPOSITORY` in that environment as well.

JFrog's pattern keeps people from deploying to `DEV`. To let them do so
anyway, for example with a local `mvn deploy`, give them `Developer` as
well:

```yaml
team-x-developers:
  roles: [Viewer, Remote Cache User, Developer]
```

The `platform` config stays the same; with `Developer` limited to `DEV`
they still cannot write to `PROD`.

Every role that has to reach the remotes needs the environment, also the
ones that only read the cache. The platform is processed before the
projects, so the roles cover the environment before a remote moves to it.

### Cluster-facing virtuals over team repositories

The same platform project can own the virtual repositories that serve as
the registry entry points for a container platform (one URL per stage to
allowlist on the clusters). A virtual may only include repositories assigned
to or shared with its own project, so this works in the *reverse* direction
of the remotes above: each team shares its docker locals with the platform
project, and the virtuals list them explicitly.

Use one virtual per stage: the prod virtual lists only `*-prod-local` repos,
so the production clusters can pull promoted images and nothing else. The
dev virtual contains everything *including* the prod locals, so promoted
images can also be spun up in dev (for example to reproduce a production
issue); the reverse direction stays impossible.

```yaml
# In a team file:
team-x-docker-dev-local:
  share_with:
    projects: [shared]
    read_only: true      # the clusters only pull
team-x-docker-prod-local:
  share_with:
    projects: [shared]
    read_only: true

# In the main file, project 'shared':
shared-docker-dev-virtual:
  type: virtual
  package_type: docker
  description: "Registry for the dev clusters: all team images"
  repositories:
    - team-x-docker-dev-local
    - team-x-docker-prod-local
    - team-y-docker-dev-local
    - team-y-docker-prod-local
shared-docker-prod-virtual:
  type: virtual
  package_type: docker
  description: "Registry for the prod clusters: promoted images only"
  repositories:
    - team-x-docker-prod-local
    - team-y-docker-prod-local
```

Name virtuals after their *content* (the tech, per the naming convention),
not after their consumer: repositories cannot be renamed, consumers can
change, and "for the Kubernetes clusters" belongs in the description.

The member lists are maintained by hand on purpose: onboarding a team is a
few reviewable lines in the platform file, next to the team's own shares.
Notes:

- Promotion itself (dev-local -> prod-local) is a pipeline concern, not
  ArtiForm's. Project roles gate it only when the global roles are set up
  for it. On a fresh Artifactory 7.161 `Developer`, `Contributor` and
  `Viewer` cover `DEV` only and `Release Manager` has no repository
  actions at all, so nobody but a `Project Admin` can deploy to a
  PROD-environment repo. A platform admin can change that, and JFrog's own
  [example](https://docs.jfrog.com/projects/docs/manage-project-roles)
  has a `Developer` that writes in `DEV` and `PROD`, so check
  `GET /access/api/v1/roles` on your instance. The `platform.roles` of the
  [recommended setup](#recommended-setup-a-platform-owned-project-for-central-repositories)
  make the gate explicit: `Developer` is limited to `DEV` and only the
  release identity has a role that deploys in `PROD`.
- Virtual repositories cannot themselves be shared; the clusters' pull
  accounts get read access through a membership (e.g. Viewer) in the
  platform project.
- Virtual repositories have no `environments` field; ArtiForm only applies
  its `[DEV]` default to other repo types. Do not set `environments` on a
  virtual yourself either, including via `defaults.repository` (defaults
  merge into every repository, virtuals too).
- This converges in one run, also on a completely empty instance: ArtiForm
  creates all project entities before any repository, and processes the
  platform project's repositories after those of the teams whose
  repositories its virtuals include (see [Ordering](#ordering)). The
  platform project may therefore live in an included file as well (for
  example `projects/common.yml`); its position among the team files does
  not matter.

### Notes

- `read_only` applies to the repo's sharing as a whole; the API has no
  per-target flag. Changing it recreates the shares (unshare + share).
- For **remote** repos, Read only serves the cache; an upstream fetch needs
  Deploy/Cache ([Permissions](https://docs.jfrog.com/administration/docs/permissions)).
  With `read_only: true`, consumers get 403 on uncached artifacts (access
  log: `DENIED DEPLOY <remote>-cache:<path>`), hence the default `false`.
  Remotes accept no deploys, so this allows no writes to the upstream.
- `read_only: false` only lifts the cap of the share; it grants nothing by
  itself. Caching also needs a role with Deploy/Cache
  (`DEPLOY_CACHE_REPOSITORY`) in the environment of the remote, see the
  [recommended setup](#recommended-setup-a-platform-owned-project-for-central-repositories).
- Sharing requires Artifactory >= 7.90.1 (`read_only` >= 7.94) and only
  works for local and remote repositories.
- A share targets a project that must exist. All project entities are
  created before any repository section runs, so a share to a brand-new
  project succeeds in the same run, whatever the order of the files or
  projects in the config.
- A consuming project's `enforce` never deletes repositories that are merely
  shared with it; ArtiForm verifies real ownership first (see
  [Enforce](../enforce.md#safety-guards)).
- `read_only` on a [project-aware](#project-aware-sharing) share of a remote
  decides whether the target projects can fill the cache from the upstream
  (`false`) or only get what is cached (`true`).

## Xray indexing and retention

`xray_index: true` only switches indexing on; Xray then applies its default
retention (90 days on a default installation). The retention and the path
patterns that the UI offers under *Xray Settings > Indexed Resources >
Configure* live in Xray, not in the repository configuration, and are
managed through the reserved `xray` key. Setting it implies
`xray_index: true` (`xray_index: false` next to it is a config error);
virtual repositories cannot be indexed.

```yaml
team-x-docker-prod-local:
  xray:
    retention_in_days: 365           # one retention for the whole repo, or:

team-x-docker-dev-local:
  xray:
    patterns:                        # "Scan By Pattern", in order, max 10
      - include: "core/**"           # ant-style, comma-separated, no leading /
        exclude: "core/external/**"  # optional
        retention_in_days: 45        # per pattern
        index_new_artifacts: true    # default true; false = keep but do not scan
      - include: "tools/**"
        retention_in_days: 10
    all_other_artifacts:             # required with patterns: everything unmatched
      retention_in_days: 90
      index_new_artifacts: true
```

The mapping follows the
[Xray repository configuration API](https://jfrog.com/help/r/xray-rest-apis/update-repositories-configurations):
`patterns` and `all_other_artifacts` form its `repo_paths_config`, every other
key (`retention_in_days`, `vuln_contextual_analysis`, `exposures`, ...) is
passed through as `repo_config`. `retention_in_days` at the repository level
and `patterns` are mutually exclusive, because Xray ignores the former as soon
as patterns are present; this also applies to a `retention_in_days` inherited
from `defaults.repository.xray`. Retention counts from the moment an artifact
is scanned; Xray caps it at 1000 days by default.

The key is authoritative when present and leaves the Xray
settings alone when absent, so repositories without an `xray` key keep whatever
was set in the UI. Drift is detected from
`GET /xray/api/v1/repos_config/{repo}` and shown in `--dry-run`; a change is
applied with one `PUT` carrying the whole Xray configuration, only when the
`xray` block itself drifted (a change to `description` alone does not touch
Xray, and an Xray-only change does not rewrite the repository). Because the
`PUT` replaces the configuration, `repo_config` settings that the config does
not mention (for example exposures enabled in the UI) are read first and sent
along unchanged.

Notes:

- Requires Xray with a license covering the repository's package type and a
  token with *Index Resources* (or admin) permission. ArtiForm checks once per
  run that Xray answers; when it does not, every repository with an `xray`
  key is reported as a failed change (exit 2), in `--dry-run` too, and nothing
  of those repositories is changed. Repositories without the key are
  unaffected.
- A brand-new repository is created with `xray_index: true` first; if Xray
  does not know it yet when the configuration is pushed, that repository is
  reported as failed and the next run applies the configuration as an update.
- Patterns are authoritative: a repository configured with a repository-wide
  `retention_in_days` while Xray still holds patterns (set earlier in the UI
  or in a previous config) is reported as drift on every run, since Xray
  ignores the retention until the patterns are gone. ArtiForm sends the new
  retention without a `repo_paths_config`; whether Xray then drops the old
  patterns depends on the Xray version. If the drift persists, delete the
  patterns once in the UI.

## Known behaviors

- `rclass` (`type`) and `package_type` are immutable; changing them is
  reported as an error (also in `--dry-run`) instead of silently recreating
  the repository.
- A configured repository that already exists outside the project is adopted
  via the attach API with `force=true`; the `projectKey` field is ignored on
  repository updates.
- With `enforce: true`, unmanaged repositories of the project are deleted
  **including all their artifacts**.
