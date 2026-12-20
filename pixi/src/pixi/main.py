import dataclasses
import posixpath
from typing import Annotated, Self

from dagger import Doc, collection, function, get, keys, object_type
from dagger_clients.core import CacheVolume, Container, Workspace

from pixi.args import (
    SOURCE_EXCLUDE,
    AutoInstallPixi,
    EnvironmentName,
    EnvironmentNames,
    LockfileMode,
    MaxCacheSize,
    PixiCommand,
    PruneCache,
    RuntimeSourcePaths,
    WorkspacePath,
)
from pixi.utils import is_excluded, local_path_dependencies, workspace_include, workspace_path
from pixi.workspace.workspace import DEFAULT_RUNTIME_IMAGE, PixiWorkspaceSource

_MANIFESTS = ("pixi.toml", "pyproject.toml")


@dataclasses.dataclass
class _Loader:
    """Loads Pixi workspaces from a Dagger workspace. Internal state of `Pixi` and `PixiWorkspaces`."""

    ws: Workspace | None = None
    include: list[str] = dataclasses.field(default_factory=list)
    pixi_cache: CacheVolume | None = None

    def _ws(self) -> Workspace:
        assert self.ws is not None
        return self.ws

    async def _manifest(self, path: str) -> tuple[str, str]:
        directory = self._ws().directory("/" + posixpath.normpath(path), include=list(_MANIFESTS))
        entries = set(await directory.entries())
        for name in _MANIFESTS:
            if name in entries:
                return name, await directory.file(name).contents()
        msg = f"No Pixi manifest found in workspace {path!r}; expected pixi.toml or pyproject.toml."
        raise ValueError(msg)

    async def load(self, path: str) -> PixiWorkspaceSource:
        """The workspace at `path`, holding only its own files, its path dependencies' and `include`'s."""
        path = posixpath.normpath(path)
        name, content = await self._manifest(path)
        include = workspace_include(path, local_path_dependencies(content, name, path), self.include)
        source = self._ws().directory("/", include=include, exclude=SOURCE_EXCLUDE, gitignore=True)
        return PixiWorkspaceSource(source=source, path=path, pixi_cache=self.pixi_cache)

    async def discover(self, exclude: list[str]) -> list[str]:
        """Workspace-root-relative paths of every pixi.lock's directory, less gitignored and excluded ones."""
        lockfiles = self._ws().directory(
            "/", include=["**/pixi.lock", "**/.gitignore"], exclude=SOURCE_EXCLUDE, gitignore=True
        )
        paths = sorted({workspace_path(lockfile) for lockfile in await lockfiles.glob("**/pixi.lock")})
        return [path for path in paths if not is_excluded(path, exclude)]


@object_type
@collection
class PixiWorkspaces:
    """Every Pixi workspace in the Dagger workspace (one per pixi.lock), keyed by its path.

    Each workspace is its own set of checks, e.g. `locked`, that can be selected
    or skipped on its own.
    """

    paths: Annotated[
        list[str],
        Doc("Pixi workspace root paths (holding pixi.lock), relative to the workspace root. `.` for the root."),
    ] = keys()

    # Not a `field()`: Dagger can't expose a `Workspace` as one.
    loader: _Loader = dataclasses.field(default_factory=_Loader)

    @function
    @get
    async def workspace(self, path: WorkspacePath) -> PixiWorkspaceSource:
        """The Pixi workspace rooted at `path`."""
        return await self.loader.load(path)


@object_type
class Pixi:
    """Entrypoint for the `pixi` module.

    Root functions operate on the Pixi workspace at the Dagger workspace root by
    default and accept `path` for nested Pixi workspaces. Use `workspace` to keep
    a `PixiWorkspaceSource` around explicitly, or `workspaces` to get them all.

    Each workspace it hands out is loaded from just its own files and those of
    its local path dependencies, so its installs rerun only when one of those
    files changes.

    Learn more in the module docs and generated SDK reference.
    """

    # Not `field()`s: Dagger can't expose a `Workspace` as one, and the rest is internal.
    loader: _Loader = dataclasses.field(default_factory=_Loader)
    exclude: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    async def create(
        cls,
        ws: Workspace,
        exclude: Annotated[
            list[str] | None,
            Doc("Glob patterns of workspace paths to leave out of `workspaces`, e.g. **/tests/_packages/**."),
        ] = None,
        include: Annotated[
            list[str] | None,
            Doc(
                "Extra glob patterns, relative to the workspace root, to load into every Pixi workspace, "
                "e.g. shared config files its tasks read from outside its own directory."
            ),
        ] = None,
        pixi_cache: Annotated[
            CacheVolume | None,
            Doc("Cache volume for Pixi's cache, e.g. one shared with another module. Defaults to `pixi-cache`."),
        ] = None,
    ) -> Self:
        return cls(loader=_Loader(ws=ws, include=include or [], pixi_cache=pixi_cache), exclude=exclude or [])

    @function
    async def workspace(self, path: WorkspacePath) -> PixiWorkspaceSource:
        """A single Pixi workspace at `path`, relative to the workspace root.

        The returned workspace can install environments, run commands, and build
        runtime images without the Pixi binary.
        """
        return await self.loader.load(path)

    @function
    async def workspaces(self) -> PixiWorkspaces:
        """Every Pixi workspace in the Dagger workspace (one per pixi.lock), less those matching `exclude`.

        Gitignored directories are skipped. Each workspace loads only when `workspace` gets it.
        """
        return PixiWorkspaces(paths=await self.loader.discover(self.exclude), loader=self.loader)

    @function
    async def environments(self, path: WorkspacePath = ".") -> list[str]:
        """Pixi environments declared by the workspace manifest."""
        return await (await self.workspace(path)).environments()

    @function
    async def install(
        self,
        environment: EnvironmentName = "default",
        path: WorkspacePath = ".",
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Install one Pixi environment into a builder container."""
        return await (await self.workspace(path)).install(
            environment=environment,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def install_environments(
        self,
        environments: EnvironmentNames,
        path: WorkspacePath = ".",
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Install selected Pixi environments into the same builder container."""
        return await (await self.workspace(path)).install_environments(
            environments=environments,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def install_all_environments(
        self,
        path: WorkspacePath = ".",
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Install every Pixi environment into the same builder container."""
        return await (await self.workspace(path)).install_all_environments(
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def runtime(
        self,
        environment: EnvironmentName = "default",
        path: WorkspacePath = ".",
        runtime_base_container: Annotated[
            Container | None,
            Doc("Runtime base container. Defaults to `ubuntu:noble`."),
        ] = None,
        runtime_image: Annotated[
            str,
            Doc("Runtime image used when `runtime_base_container` is not set."),
        ] = DEFAULT_RUNTIME_IMAGE,
        base_container: Annotated[
            Container | None,
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag for the builder. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi builder image reference. Overrides `pixi_version`."),
        ] = None,
        runtime_source_paths: Annotated[
            RuntimeSourcePaths | None,
            Doc("Relative source paths or glob patterns to copy into the runtime image. Defaults to the full source."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Build a runtime container with one Pixi environment and no Pixi binary."""
        return await (await self.workspace(path)).runtime(
            environment=environment,
            runtime_base_container=runtime_base_container,
            runtime_image=runtime_image,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            runtime_source_paths=runtime_source_paths,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def runtime_environments(
        self,
        environments: EnvironmentNames,
        entrypoint_environment: EnvironmentName = "default",
        path: WorkspacePath = ".",
        runtime_base_container: Annotated[
            Container | None,
            Doc("Runtime base container. Defaults to `ubuntu:noble`."),
        ] = None,
        runtime_image: Annotated[
            str,
            Doc("Runtime image used when `runtime_base_container` is not set."),
        ] = DEFAULT_RUNTIME_IMAGE,
        base_container: Annotated[
            Container | None,
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag for the builder. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi builder image reference. Overrides `pixi_version`."),
        ] = None,
        runtime_source_paths: Annotated[
            RuntimeSourcePaths | None,
            Doc("Relative source paths or glob patterns to copy into the runtime image. Defaults to the full source."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Build a runtime container with selected Pixi environments and no Pixi binary."""
        return await (await self.workspace(path)).runtime_environments(
            environments=environments,
            entrypoint_environment=entrypoint_environment,
            runtime_base_container=runtime_base_container,
            runtime_image=runtime_image,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            runtime_source_paths=runtime_source_paths,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def runtime_all_environments(
        self,
        entrypoint_environment: EnvironmentName = "default",
        path: WorkspacePath = ".",
        runtime_base_container: Annotated[
            Container | None,
            Doc("Runtime base container. Defaults to `ubuntu:noble`."),
        ] = None,
        runtime_image: Annotated[
            str,
            Doc("Runtime image used when `runtime_base_container` is not set."),
        ] = DEFAULT_RUNTIME_IMAGE,
        base_container: Annotated[
            Container | None,
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag for the builder. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi builder image reference. Overrides `pixi_version`."),
        ] = None,
        runtime_source_paths: Annotated[
            RuntimeSourcePaths | None,
            Doc("Relative source paths or glob patterns to copy into the runtime image. Defaults to the full source."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Build a runtime container with every Pixi environment and no Pixi binary."""
        return await (await self.workspace(path)).runtime_all_environments(
            entrypoint_environment=entrypoint_environment,
            runtime_base_container=runtime_base_container,
            runtime_image=runtime_image,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            runtime_source_paths=runtime_source_paths,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )

    @function
    async def run(
        self,
        args: PixiCommand,
        environment: EnvironmentName = "default",
        path: WorkspacePath = ".",
        base_container: Annotated[
            Container | None,
            Doc("Container to run in. Defaults to a Pixi image pinned to the workspace."),
        ] = None,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
        auto_install_pixi: AutoInstallPixi = True,
        prune_cache: PruneCache = True,
        max_cache_size: MaxCacheSize = 100,
    ) -> Container:
        """Install one environment and run a command through Pixi."""
        return await (await self.workspace(path)).run(
            args=args,
            environment=environment,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )
