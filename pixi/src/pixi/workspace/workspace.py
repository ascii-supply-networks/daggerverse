import posixpath
from typing import Annotated

import dagger
from dagger import Doc, check, field, function, object_type
from dagger.telemetry import get_tracer
from dagger_clients.core import CacheVolume, Container, Directory, ReturnType, core

from pixi.args import (
    AutoInstallPixi,
    EnvironmentName,
    EnvironmentNames,
    LockfileMode,
    MaxCacheSize,
    PixiCommand,
    PruneCache,
    RuntimeSourcePaths,
)
from pixi.utils import (
    _DEFAULT_VERSION,
    _PIXI_BIN,
    _PIXI_CACHE_DIR,
    build_bash_entrypoint,
    build_cache_prune_script,
    build_pixi_install_all_args,
    build_pixi_install_args,
    build_pixi_lock_check_args,
    build_pixi_run_args,
    build_pixi_shell_hook_args,
    image_ref,
    normalize_environments,
    normalize_runtime_source_paths,
    parse_environments,
    parse_requires_pixi,
    resolve_specifier,
)

DEFAULT_RUNTIME_IMAGE = "ubuntu:noble"
_RUNTIME_ENTRYPOINT = "/usr/local/bin/pixi-entrypoint"


@object_type
class PixiWorkspaceSource:
    """A Pixi workspace rooted at a pixi.lock.

    Carries the workspace's files and those of its local path dependencies, at
    paths relative to the Dagger workspace root, so a nested workspace can still
    reach a sibling like `../my-dep`. Files nothing in the workspace refers to
    are left out, so editing them doesn't invalidate its installs.

    Named `PixiWorkspaceSource` (not `PixiWorkspace`) to avoid colliding with
    the top-level `Pixi` constructor when composed in a parent module.
    """

    source: Annotated[
        Directory,
        Doc("The workspace's files and its local path dependencies, at workspace-root-relative paths."),
    ] = field()

    path: Annotated[
        str,
        Doc("Workspace root path (holding pixi.lock), relative to the Dagger workspace root. `.` for the root."),
    ] = field(default=".")

    # Not a `field()`: the volume holding Pixi's cache, from the `Pixi` settings.
    pixi_cache: CacheVolume | None = None

    def _ws_dir(self) -> Directory:
        return self.source if self.path == "." else self.source.directory(self.path)

    async def _manifest_name(self) -> str:
        entries = set(await self._ws_dir().entries())
        if "pixi.toml" in entries:
            return "pixi.toml"
        if "pyproject.toml" in entries:
            return "pyproject.toml"
        msg = f"No Pixi manifest found in workspace {self.path!r}; expected pixi.toml or pyproject.toml."
        raise ValueError(msg)

    async def _manifest_contents(self) -> tuple[str, str]:
        name = await self._manifest_name()
        return name, await self._ws_dir().file(name).contents()

    async def _resolved_image(self, pixi_version: str | None, image: str | None) -> str:
        if image is not None:
            return image
        return image_ref(pixi_version or await self.pixi_version())

    def _pixi_cache(self) -> CacheVolume:
        return self.pixi_cache or core().cache_volume("pixi-cache")

    async def _install_base(
        self,
        *,
        base_container: Container | None,
        pixi_version: str | None,
        image: str | None,
        auto_install_pixi: bool,
    ) -> Container:
        source = self.source
        if base_container is None:
            ctr = core().container().from_(await self._resolved_image(pixi_version, image))
        else:
            ctr = base_container
            if auto_install_pixi and not await self._has_pixi(ctr):
                ctr = await self.with_pixi(ctr, pixi_version=pixi_version, image=image)
        ctr = await self._with_cache(ctr)
        return (
            ctr.with_directory("/work", source)
            .with_workdir(self._workdir())
            .with_env_variable("PIXI_NO_PROGRESS", "true")
        )

    @staticmethod
    async def _has_pixi(ctr: Container) -> bool:
        """Check whether pixi is on $PATH in the given container."""
        with get_tracer().start_as_current_span("detect pixi on PATH") as span:
            exit_code = await ctr.with_exec(["sh", "-c", "command -v pixi"], expect=ReturnType.ANY).exit_code()
            found = exit_code == 0
            span.set_attribute("pixi.found", found)
            return found

    @staticmethod
    async def _has_cache(ctr: Container, path: str) -> bool:
        """Whether `path` already holds a populated Pixi cache in the container.

        A deliberately prepared base may ship a warm cache baked at `PIXI_CACHE_DIR`;
        mounting an empty volume over it would hide it.
        """
        try:
            return len(await ctr.directory(path).entries()) > 0
        except dagger.DaggerError:
            return False

    async def _with_cache(self, ctr: Container) -> Container:
        """Point Pixi at the shared cache volume.

        Pixi keeps conda packages, repodata, and PyPI downloads under
        `PIXI_CACHE_DIR`. A base that already sets it gets the volume mounted at
        that path unless it ships a populated cache there.
        """
        cache_dir = await ctr.env_variable("PIXI_CACHE_DIR")
        if cache_dir:
            if not await self._has_cache(ctr, cache_dir):
                ctr = ctr.with_mounted_cache(cache_dir, self._pixi_cache())
            return ctr
        return ctr.with_env_variable("PIXI_CACHE_DIR", _PIXI_CACHE_DIR).with_mounted_cache(
            _PIXI_CACHE_DIR, self._pixi_cache()
        )

    @staticmethod
    async def _prune_cache(ctr: Container, max_cache_size: int) -> Container:
        script = build_cache_prune_script("${PIXI_CACHE_DIR}", max_cache_size)
        with get_tracer().start_as_current_span("prune pixi cache") as span:
            span.set_attribute("pixi.cache_max_size_gib", max_cache_size)
            executed = ctr.with_exec(["sh", "-c", script])
            ctr = await executed.sync()
            # The gate reports on stderr what was measured; surface it on the span.
            summary = (await executed.stderr()).strip()
            if summary:
                span.set_attribute("pixi.cache_prune_summary", summary)
        return ctr

    def _workdir(self) -> str:
        return "/work" if self.path == "." else posixpath.join("/work", self.path)

    def _env_dir(self, environment: str) -> str:
        return posixpath.join(self._workdir(), ".pixi", "envs", environment)

    @function
    async def with_pixi(
        self,
        container: Annotated[Container, Doc("Container to install the Pixi binary into.")],
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version to install. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference to copy the binary from. Overrides `pixi_version`."),
        ] = None,
    ) -> Container:
        """Copy the Pixi binary into a container.

        Useful with a custom `base_container` that doesn't ship Pixi. Copies the
        static binary from the official image to `/usr/local/bin/pixi`.
        """
        image_ref_value = await self._resolved_image(pixi_version, image)
        with get_tracer().start_as_current_span("install pixi binary") as span:
            span.set_attribute("pixi.image", image_ref_value)
            pixi_bin = core().container().from_(image_ref_value).file(_PIXI_BIN)
            return await container.with_file(_PIXI_BIN, pixi_bin, permissions=0o755).sync()

    @function
    async def pixi_version(self) -> str:
        """The Pixi version this workspace requires as a concrete image tag."""
        name, content = await self._manifest_contents()
        specifier = parse_requires_pixi(content, name)
        if specifier is None:
            return _DEFAULT_VERSION
        return resolve_specifier(specifier)

    @function
    async def environments(self) -> list[str]:
        """Pixi environments declared by the workspace manifest."""
        name, content = await self._manifest_contents()
        return parse_environments(content, name)

    @function
    async def install(
        self,
        environment: EnvironmentName = "default",
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to this workspace."),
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
        """Install a Pixi environment from the committed lock file."""
        return await self.install_environments(
            environments=[environment],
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
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to this workspace."),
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
        """Install selected Pixi environments into one container."""
        names = normalize_environments(environments)
        with get_tracer().start_as_current_span("pixi install") as span:
            span.set_attribute("workspace.path", self.path)
            span.set_attribute("pixi.environments", ",".join(names))
            ctr = await self._install_base(
                base_container=base_container,
                pixi_version=pixi_version,
                image=image,
                auto_install_pixi=auto_install_pixi,
            )
            for environment in names:
                args = build_pixi_install_args(environment, lockfile_mode)
                span.add_event(
                    "pixi install environment", {"pixi.environment": environment, "pixi.install_args": " ".join(args)}
                )
                ctr = ctr.with_exec(args)
            ctr = await ctr.sync()
        if prune_cache:
            ctr = await self._prune_cache(ctr, max_cache_size)
        return ctr

    @function
    async def install_all_environments(
        self,
        base_container: Annotated[
            Container | None,
            Doc("Container to install into. Defaults to a Pixi image pinned to this workspace."),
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
        """Install every Pixi environment declared by the lock file into one container."""
        with get_tracer().start_as_current_span("pixi install all") as span:
            span.set_attribute("workspace.path", self.path)
            args = build_pixi_install_all_args(lockfile_mode)
            span.set_attribute("pixi.install_args", " ".join(args))
            ctr = await self._install_base(
                base_container=base_container,
                pixi_version=pixi_version,
                image=image,
                auto_install_pixi=auto_install_pixi,
            )
            ctr = await ctr.with_exec(args).sync()
        if prune_cache:
            ctr = await self._prune_cache(ctr, max_cache_size)
        return ctr

    @function
    async def runtime(
        self,
        environment: EnvironmentName = "default",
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
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to this workspace."),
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
        return await self.runtime_environments(
            environments=[environment],
            entrypoint_environment=environment,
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
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to this workspace."),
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
        names = normalize_environments([entrypoint_environment, *environments])
        builder = await self.install_environments(
            environments=names,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )
        return await self._runtime_from_builder(
            builder=builder,
            environments=names,
            entrypoint_environment=entrypoint_environment,
            runtime_base_container=runtime_base_container,
            runtime_image=runtime_image,
            runtime_source_paths=runtime_source_paths,
            lockfile_mode=lockfile_mode,
        )

    @function
    async def runtime_all_environments(
        self,
        entrypoint_environment: EnvironmentName = "default",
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
            Doc("Builder container to install with Pixi. Defaults to a Pixi image pinned to this workspace."),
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
        names = normalize_environments(await self.environments())
        if entrypoint_environment not in names:
            msg = f"Entrypoint environment {entrypoint_environment!r} is not declared by workspace {self.path!r}."
            raise ValueError(msg)
        builder = await self.install_all_environments(
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )
        return await self._runtime_from_builder(
            builder=builder,
            environments=names,
            entrypoint_environment=entrypoint_environment,
            runtime_base_container=runtime_base_container,
            runtime_image=runtime_image,
            runtime_source_paths=runtime_source_paths,
            lockfile_mode=lockfile_mode,
        )

    async def _runtime_from_builder(
        self,
        *,
        builder: Container,
        environments: list[str],
        entrypoint_environment: str,
        runtime_base_container: Container | None,
        runtime_image: str,
        runtime_source_paths: list[str] | None,
        lockfile_mode: str,
    ) -> Container:
        source = self.source
        workdir = self._workdir()
        source_paths = normalize_runtime_source_paths(runtime_source_paths)
        shell_hook = await builder.with_exec(
            build_pixi_shell_hook_args(entrypoint_environment, lockfile_mode, json=False, shell="bash")
        ).stdout()
        runtime = runtime_base_container
        if runtime is None:
            runtime = core().container().from_(runtime_image)
        if source_paths == []:
            runtime = runtime.with_directory("/work", core().directory())
        else:
            runtime = runtime.with_directory("/work", source, include=source_paths)
        runtime = (
            runtime.with_workdir(workdir)
            .with_new_file(_RUNTIME_ENTRYPOINT, build_bash_entrypoint(shell_hook), permissions=0o755)
            .with_entrypoint([_RUNTIME_ENTRYPOINT])
        )
        for environment in environments:
            runtime = runtime.with_directory(self._env_dir(environment), builder.directory(self._env_dir(environment)))
        return await runtime.sync()

    @check
    @function
    async def locked(
        self,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
    ) -> None:
        """Verify this workspace's lock file is up to date for all environments."""
        with get_tracer().start_as_current_span("pixi locked") as span:
            span.set_attribute("workspace.path", self.path)
            source = self.source
            image_ref_value = await self._resolved_image(pixi_version, image)
            workdir = "/work" if self.path == "." else posixpath.join("/work", self.path)
            args = build_pixi_lock_check_args()
            span.set_attribute("pixi.lock_args", args)
            ctr = await self._with_cache(core().container().from_(image_ref_value))
            await (
                ctr.with_directory("/work", source)
                .with_workdir(workdir)
                .with_env_variable("PIXI_NO_PROGRESS", "true")
                .with_exec(args)
                .sync()
            )

    @function
    async def run(
        self,
        args: PixiCommand,
        environment: EnvironmentName = "default",
        base_container: Annotated[
            Container | None,
            Doc("Container to run in. Defaults to a Pixi image pinned to this workspace."),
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
        """Install the environment and run a command through `pixi run`."""
        ctr = await self.install(
            environment=environment,
            base_container=base_container,
            pixi_version=pixi_version,
            image=image,
            lockfile_mode=lockfile_mode,
            auto_install_pixi=auto_install_pixi,
            prune_cache=prune_cache,
            max_cache_size=max_cache_size,
        )
        command = build_pixi_run_args(args, environment, lockfile_mode)
        with get_tracer().start_as_current_span("pixi run") as span:
            span.set_attribute("pixi.run_args", command)
            return await ctr.with_exec(command).sync()

    @function
    async def shell_hook(
        self,
        environment: EnvironmentName = "default",
        json: Annotated[bool, Doc("Emit shell hook environment as JSON.")] = True,
        pixi_version: Annotated[
            str | None,
            Doc("Pixi version image tag. Defaults to the version detected from the workspace."),
        ] = None,
        image: Annotated[
            str | None,
            Doc("Full Pixi image reference. Overrides `pixi_version`."),
        ] = None,
        lockfile_mode: LockfileMode = "locked",
    ) -> str:
        """Return Pixi's activation shell hook for a named environment."""
        image_ref_value = await self._resolved_image(pixi_version, image)
        workdir = "/work" if self.path == "." else posixpath.join("/work", self.path)
        args = build_pixi_shell_hook_args(environment, lockfile_mode, json=json)
        return await (
            core()
            .container()
            .from_(image_ref_value)
            .with_directory("/work", self.source)
            .with_workdir(workdir)
            .with_env_variable("PIXI_NO_PROGRESS", "true")
            .with_exec(args)
            .stdout()
        )
