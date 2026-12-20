---
icon: lucide/package
title: Overview
description: A Dagger module for Pixi-managed Python projects and environments.
---

# pixi

A [Dagger](https://dagger.io) module for [Pixi](https://pixi.prefix.dev/latest/)
Python projects.

!!! note "API reference"

    This site is a tutorial. The generated SDK reference is published on the
    [Daggerverse](https://daggerverse.dev/mod/github.com/ascii-supply-networks/daggerverse/pixi).

!!! note "Upstream inspiration"

    This module is heavily inspired by the
    [`uv` module](https://daggerverse.docs.typesafe.ai/uv/) in
    [`typesafe-ai/daggerverse`](https://github.com/typesafe-ai/daggerverse), adapted
    from uv-managed Python workspaces to Pixi-managed workspaces.

The module keeps Pixi itself as the authority for dependency installation. It
installs named Pixi environments in [Dagger](https://dagger.io) containers,
runs commands through Pixi, and builds runtime images without the Pixi binary.

!!! info "Dagger 1.0"

    The module targets Dagger 1.0 (currently `v1.0.0-beta.33`) and reads your
    project through the [Workspace API](https://docs.dagger.io/): there is no
    `source` argument any more. Pin a `0.x` tag of the module if you are still on
    Dagger 0.x.

## Installation

Install it into your workspace, which makes its checks (one `locked` per Pixi
workspace) available to `dagger check`:

```console
$ dagger install github.com/ascii-supply-networks/daggerverse/pixi
```

Or add it as a client of your own Dagger module:

```console
$ dagger module client add github.com/ascii-supply-networks/daggerverse/pixi
```

Configure it per workspace in `dagger.toml`, e.g. to skip test fixtures:

```toml
[modules.pixi.settings]
exclude = ["**/tests/_packages/**"]
```

## Quickstart

=== "CLI"

    ```console
    $ dagger call pixi install --environment default
    $ dagger call pixi install --environment default --lockfile-mode frozen
    $ dagger call pixi install-environments --environments default --environments docs
    $ dagger call pixi runtime-environments --environments default --environments docs
    $ dagger call pixi run --args python --args --version
    ```

    Verify every Pixi workspace's lock file is up to date:

    ```console
    $ dagger check --pixi
    ```

=== "Python SDK"

    ```python
    from dagger_clients.pixi import pixi

    ctr = pixi(ws).install(environment="default")
    runtime = pixi(ws).runtime_environments(
        environments=["default", "docs"],
        entrypoint_environment="default",
    )
    ```

    `ws` is the Dagger workspace the module reads. In your own module, take
    `ws: Workspace` as an argument and Dagger fills it in. To read a directory
    instead, pass `directory.as_workspace()`.

Pass `--path` only when the Pixi workspace is not at the Dagger workspace root.
Pass `--lockfile-mode frozen` when CI or image builds must fail on stale
lockfiles instead of using the default `locked` mode.

## API Shape

- `Pixi` reads the Dagger workspace and exposes the Pixi workspace at `.` by default.
- `PixiWorkspaceSource` represents one Pixi workspace rooted at a `pixi.lock`, loaded from
  just its own files and its local path dependencies.
- `workspaces` is a collection of every Pixi workspace, each with its own `locked` check.
- `install` creates a Pixi-based container with one named environment installed.
- `install_environments` installs selected environments into the same Pixi-based container.
- `runtime` and `runtime_environments` copy installed Pixi environments into a runtime image without the Pixi binary.
- `runtime_source_paths` limits runtime images to the source paths a target needs.
- `run` executes a command through Pixi in a named environment.

Pixi features are not installed directly. Define environments from features in
`pyproject.toml` or `pixi.toml`, then pass those environment names to the module.

## Where to go next

- [Building containers](building.md) - install and run Pixi environments in Dagger containers.
- [Environments and features](environments.md) - map Pixi features to installable environments.
- [SDK reference](https://daggerverse.dev/mod/github.com/ascii-supply-networks/daggerverse/pixi)
