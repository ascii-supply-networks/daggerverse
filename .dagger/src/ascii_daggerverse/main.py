"""CI and docs helpers for the ASCII Daggerverse repository."""

from collections.abc import Awaitable, Callable

import anyio
from dagger import check, function, object_type
from dagger.telemetry import get_tracer
from dagger_clients.core import Container, Directory, Workspace, core
from dagger_clients.pixi import pixi

_SOURCE_EXCLUDE = [
    "**/__pycache__",
    "**/*.pyc",
    "**/.git",
    "**/.pixi",
    "**/.venv",
    "**/.pytest_cache",
    "**/.ruff_cache",
    "**/.mypy_cache",
    "**/.cache",
    "**/.direnv",
    "**/.devenv",
    "**/node_modules",
    "**/dist",
    "**/build",
    "**/site",
    "**/*.egg-info",
]

_LANDING_PROJECT = ".docs"
_FIXTURES = "pixi/tests/_packages"
_ZENSICAL_GLOB = "*/zensical.toml"


def _src() -> Directory:
    """The repository, less caches, environments and gitignored files."""
    return core().current_workspace().directory("/", exclude=_SOURCE_EXCLUDE, gitignore=True)


def _ws() -> Workspace:
    return core().current_workspace()


def _assert_equal(actual: object, expected: object) -> None:
    if actual != expected:
        msg = f"expected {expected!r}, got {actual!r}"
        raise AssertionError(msg)


async def _in_span(check: Callable[[], Awaitable[object]]) -> None:
    """Run one of `all_pixi`'s sub-checks in a span named after it, so a trace shows which one failed."""
    with get_tracer().start_as_current_span(check.__name__):
        await check()


def _base() -> Container:
    return (
        core()
        .container()
        .from_("ghcr.io/prefix-dev/pixi:0.87.0")
        .with_workdir("/workspace")
        .with_env_variable("PIXI_CACHE_DIR", "/mnt/cache/pixi")
        .with_mounted_cache("/mnt/cache/pixi", core().cache_volume("pixi-cache"))
        .with_env_variable("PIXI_NO_PROGRESS", "true")
    )


@object_type
class AsciiDaggerverse:
    """CI and docs helpers for the ASCII Daggerverse repository."""

    @check
    @function
    async def python(self) -> None:
        """Run Python unit and lint checks through the root Pixi environment."""
        ctr = _base().with_directory("/workspace", _src())
        await (
            ctr.with_exec(["pixi", "install", "--locked", "--environment", "default"])
            .with_exec(["pixi", "run", "--frozen", "test"])
            .with_exec(["pixi", "run", "--frozen", "lint"])
            .with_exec(["pixi", "run", "--frozen", "format-check"])
            .sync()
        )

    @function
    async def docs_build(self) -> Directory:
        """Build the combined static docs site."""
        ctr = _base().with_directory("/workspace", _src())
        combined = await self._zensical_site(ctr, _LANDING_PROJECT)
        modules = sorted(
            module
            for module in (path.rsplit("/", 1)[0] for path in await _src().glob(_ZENSICAL_GLOB))
            if not module.startswith(".")
        )
        for module in modules:
            combined = combined.with_directory(module, await self._zensical_site(ctr, module))
        return combined

    async def _zensical_site(self, ctr: Container, project: str) -> Directory:
        """Build one Zensical site and return its generated site directory."""
        return ctr.with_exec(
            [
                "pixi",
                "run",
                "--frozen",
                "python",
                "-m",
                "zensical",
                "build",
                "-f",
                f"{project}/zensical.toml",
                "--clean",
            ]
        ).directory(f"/workspace/{project}/site")

    @check
    @function
    async def docs(self) -> None:
        """Build the module documentation site."""
        await (await self.docs_build()).sync()

    # ---- pixi module checks ----

    @check
    @function
    async def all_pixi(self) -> None:
        """Exercise the `pixi` module against the fixture workspaces, all at once."""
        checks = [
            self.pixi_discovers_workspaces,
            self.pixi_install_and_run,
            self.pixi_runtime_without_pixi,
            self.pixi_runtime_named_environment,
            self.pixi_locked_detects_stale_lock,
            self.pixi_loads_path_dependencies,
        ]
        async with anyio.create_task_group() as tg:
            for sub in checks:
                tg.start_soon(_in_span, sub)

    @function
    async def pixi_discovers_workspaces(self) -> None:
        """`workspaces` finds one workspace per pixi.lock and honours `exclude`."""
        found = await pixi(_ws(), exclude=["pixi"]).workspaces().keys()
        _assert_equal(
            found,
            [
                ".",
                f"{_FIXTURES}/clean",
                f"{_FIXTURES}/named-env",
                f"{_FIXTURES}/pyproject",
                f"{_FIXTURES}/stale-lock",
            ],
        )
        excluded = await pixi(_ws(), exclude=["**/tests/_packages/**"]).workspaces().keys()
        _assert_equal(excluded, [".", "pixi"])

    @function
    async def pixi_install_and_run(self) -> None:
        """`run` installs the default environment and runs a task through Pixi."""
        out = await pixi(_ws()).run(["hello"], path=f"{_FIXTURES}/clean").stdout()
        _assert_equal(out.strip(), "clean")

    @function
    async def pixi_runtime_without_pixi(self) -> None:
        """`runtime` activates the environment in an image that has no Pixi binary."""
        ctr = pixi(_ws()).runtime(path=f"{_FIXTURES}/clean")
        out = await ctr.with_exec(
            ["sh", "-c", "command -v pixi || echo no-pixi; python -c 'import sys; print(sys.version_info[:2])'"],
            use_entrypoint=True,
        ).stdout()
        _assert_equal(out.split(), ["no-pixi", "(3,", "13)"])

    @function
    async def pixi_runtime_named_environment(self) -> None:
        """`runtime_environments` copies the named environments and activates the entrypoint one."""
        ctr = pixi(_ws()).runtime_environments(["dev"], entrypoint_environment="dev", path=f"{_FIXTURES}/named-env")
        out = await ctr.with_exec(["python", "-m", "pytest", "--version"], use_entrypoint=True).stdout()
        if "pytest" not in out:
            msg = f"expected pytest in the dev runtime, got {out!r}"
            raise AssertionError(msg)

    @function
    async def pixi_locked_detects_stale_lock(self) -> None:
        """`locked` passes on an up-to-date lock file and fails on a stale one."""
        workspaces = pixi(_ws()).workspaces()
        clean = workspaces.get(f"{_FIXTURES}/clean").locked()
        _assert_equal(await clean.pass_(), True)
        stale = workspaces.get(f"{_FIXTURES}/stale-lock").locked()
        _assert_equal(await stale.pass_(), False)

    @function
    async def pixi_loads_path_dependencies(self) -> None:
        """A workspace loads its own files and its path dependencies', and nothing else."""
        tree = (
            core()
            .directory()
            .with_new_file(
                "apps/app/pixi.toml",
                '[workspace]\nname = "app"\nchannels = []\nplatforms = []\n\n'
                '[pypi-dependencies]\nlib = { path = "../../libs/lib", editable = true }\n',
            )
            .with_new_file("apps/app/pixi.lock", "")
            .with_new_file("apps/app/app.py", "")
            .with_new_file("apps/app/.pixi/envs/default/junk.py", "")
            .with_new_file("libs/lib/lib.py", "")
            .with_new_file("unrelated/other.py", "")
            .with_new_file("shared/config.toml", "")
        )
        source = pixi(tree.as_workspace(), include=["shared/*.toml"]).workspace("apps/app").source()
        _assert_equal(
            sorted(await source.glob("**/*.*")),
            ["apps/app/app.py", "apps/app/pixi.lock", "apps/app/pixi.toml", "libs/lib/lib.py", "shared/config.toml"],
        )
