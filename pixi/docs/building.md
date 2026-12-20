---
icon: lucide/package
title: Building containers
description: Install Pixi environments in Dagger containers and build runtime images without shipping Pixi itself.
---

# Building containers

This is the module's core feature: turning a [Pixi](https://pixi.prefix.dev/latest/)
workspace into a [Dagger](https://dagger.io) container with one or more named
environments installed.

Pixi remains responsible for solving, locking, and installing. The module provides
the Dagger shape around it: input selection, cache volumes, environment selection,
and runtime images that keep the installed
`.pixi/envs/*` directories but leave the Pixi binary behind.

??? abstract "The mental model"

    ```mermaid
    graph LR
      P["Pixi<br/><i>Dagger workspace</i>"] -->|workspace / workspaces| WS["PixiWorkspaceSource<br/><i>one per pixi.lock</i>"]
      P -->|install / run / runtime| Root["Default workspace<br/><i>path = .</i>"]
      WS -->|install_environments| Builder["Builder container<br/><i>Pixi image</i>"]
      Builder -->|runtime_environments| Runtime["Runtime container<br/><i>no Pixi binary</i>"]
    ```

    - **`Pixi`** reads your Dagger workspace. Its root functions use the Pixi
      workspace at `.` and accept `path` when it lives deeper in the tree.
    - **`PixiWorkspaceSource`** is one Pixi workspace rooted at a `pixi.lock`. It is
      useful when you want to keep a workspace object around explicitly.
    - **Builder containers** use a Pixi image and can run `pixi install` / `pixi run`.
    - **Runtime containers** copy selected `.pixi/envs/*` directories and an
      entrypoint into a fresh image.

## `install` - the one-call path

`install` returns a builder-style container with one Pixi environment installed.

=== "CLI"

    ```console
    $ dagger call pixi install --environment default
    ```

=== "Python SDK"

    ```python
    from dagger_clients.pixi import pixi

    ctr = pixi(ws).install(environment="default")
    ```

Use `run` for a one-off command in that environment:

=== "CLI"

    ```console
    $ dagger call pixi run --args python --args --version
    ```

=== "Python SDK"

    ```python
    ctr = pixi(ws).run(args=["python", "--version"])
    ```

## Lockfile mode

Install, run, and runtime image methods default to Pixi's `--locked` mode for
compatibility. Use `lockfile_mode="frozen"` for CI/container builds that must
fail when `pixi.lock` is stale.

=== "CLI"

    ```console
    $ dagger call pixi install --environment default --lockfile-mode frozen
    ```

=== "Python SDK"

    ```python
    ctr = pixi(ws).install(
        environment="default",
        lockfile_mode="frozen",
    )
    ```

## Multiple environments

`install_environments` installs several Pixi environments into the same builder
container.

=== "CLI"

    ```console
    $ dagger call pixi install-environments \
        --environments default \
        --environments docs
    ```

=== "Python SDK"

    ```python
    ctr = pixi(ws).install_environments(
        environments=["default", "docs"],
    )
    ```

To install every declared environment, use `install_all_environments`.

## Runtime images

Use `runtime` or `runtime_environments` for deployable images. The module installs
with Pixi in a builder, copies the selected `.pixi/envs/*` directories and a Bash
entrypoint into a runtime image, and leaves the Pixi binary behind.

=== "CLI"

    ```console
    $ dagger call pixi runtime-environments \
        --environments default \
        --environments model-downloader \
        --entrypoint-environment default
    ```

=== "Python SDK"

    ```python
    runtime = pixi(ws).runtime_environments(
        environments=["default", "model-downloader"],
        entrypoint_environment="default",
    )
    ```

For a tighter runtime image, copy only the source paths that target needs:

```python
runtime = pixi(ws).runtime_environments(
    environments=["default", "model-downloader"],
    entrypoint_environment="default",
    runtime_source_paths=[
        "pyproject.toml",
        "pixi.lock",
        "src/shared_library",
        "src/codelocation_patents_v2/codelocation_patents_v2",
        "src/codelocation_patents_v2/scripts",
        "src/codelocation_patents_v2/config",
    ],
)
```

`runtime_source_paths` is relative to the Dagger workspace root and accepts paths or glob patterns.
For a nested Pixi workspace, include the workspace prefix when needed.

## Choosing images

The default builder image is pinned in
[`pixi/src/pixi/images/pixi/Dockerfile`](https://github.com/ascii-supply-networks/daggerverse/blob/main/pixi/src/pixi/images/pixi/Dockerfile)
and kept current by Dependabot. When the workspace declares `requires-pixi`, the
module uses the concrete version resolved from it instead. Pass `pixi_version` or
`image` to override it.

Pass `base_container` when the builder needs system packages, private registry
auth, or another platform. If that base doesn't ship `pixi`, the module copies
the static binary from the official image to `/usr/local/bin/pixi`
(`auto_install_pixi=True` by default). You can also call
`workspace(...).with_pixi(container)` yourself. The base still needs `sh` and CA
certificates for Pixi to download packages.

## Caching

By default, the module mounts a Dagger cache volume at `/mnt/cache/pixi` and sets
`PIXI_CACHE_DIR` to point there. Conda packages, repodata, and PyPI downloads are
then shared across builds, so a second install that hits the same versions skips
the network.

If your `base_container` already sets `PIXI_CACHE_DIR` and has no populated
directory there, the module mounts the cache volume at that path instead. A base
that ships a warm cache at `PIXI_CACHE_DIR` is left untouched.

The cache volume is emptied after an install once it grows past `max_cache_size`
GiB (100 by default). Pass `prune_cache=False` to disable this, or
`max_cache_size=0` to prune after every install.

The default runtime image is `ubuntu:noble`. Pass `runtime_image` or
`runtime_base_container` when the final image needs operating-system packages,
users, certificates, or another base.

## What each workspace loads

Each `PixiWorkspaceSource` is loaded from just the files its installs can read:

- the workspace's own directory, less caches, `.pixi`, virtualenvs, build output
  and gitignored files;
- the directories of its local path dependencies (`{ path = "../lib" }` in any
  `dependencies`, `pypi-dependencies`, feature or target table, and
  `package.build.source`).

Dagger caches each workspace by those contents, so editing an unrelated part of
the repository doesn't rerun its installs. When a task reads files from outside
the workspace, add them with the `include` setting:

```toml
[modules.pixi.settings]
include = ["shared/config/*.toml"]
```

## Dagger modules as dependencies

Dagger 1.0 modules commit the SDK and clients that `dagger generate` writes
(`sdk/`, `clients/`), so a Pixi workspace that is itself a Dagger module installs
them like any other local path dependency. The module no longer runs Dagger
codegen, and `dagger_codegen` is gone.
