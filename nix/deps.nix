{
  version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;

  runtimePythonDeps =
    ps: with ps; [
      dbus-python
      # nixpkgs is renaming toggl-cli to togglcli; take whichever this nixpkgs has (new name first, so
      # an old name that becomes a throwing alias is never touched)
      (ps.togglcli or ps.toggl-cli)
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
