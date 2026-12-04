let
  # Upstream renamed toggl-cli to togglcli; nixpkgs 26.11 still has the old package, whose
  # metadata check fails ("No package metadata was found for toggl-cli"). Until the backport lands
  # (nixpkgs #593459) build the old package under the new name. New name first, so an old name that
  # becomes a throwing alias is never touched. The flake check `togglcli-workaround` fails once this
  # is no longer needed.
  togglcli = ps: ps.togglcli or (ps.toggl-cli.overridePythonAttrs { pname = "togglcli"; });
  togglcliWorkaroundNeeded = ps: !(ps ? togglcli);
in
{
  inherit togglcliWorkaroundNeeded;

  version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;

  runtimePythonDeps =
    ps: with ps; [
      dbus-python
      (togglcli ps)
      pendulum
      sortedcontainers
      pygobject3
      requests
    ];

  systemDeps =
    pkgs: with pkgs; [
      gobject-introspection
      gtk3
      dbus
      glib
    ];
}
